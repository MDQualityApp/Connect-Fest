import json
import uuid
from datetime import timedelta
import frappe
from frappe.utils import now_datetime, flt, cint
from connectfest.services.common import (
	extract_request_data,
	parse_boolean,
	safe_str,
	parse_stall_numbers,
	handle_api_errors,
	generate_stall_id,
	set_cached_record,
	save_image_from_base64_or_url,
	log_and_return_error,
	format_full_url,
	STALL_LOCK_PREFIX,
	STALL_CACHE_PREFIX,
	VALID_SOURCES,
)
from connectfest.services.pricing import get_tier_pricing
from connectfest.services.auth import check_admin_permission, ensure_frappe_user

STALLS_INVENTORY_CACHE_KEY = "connectfest:stalls:public_inventory"


def invalidate_stalls_cache():
	"""Invalidates Redis cache for floor map and stalls inventory."""
	try:
		cache = frappe.cache()
		cache.delete(cache.make_key(STALLS_INVENTORY_CACHE_KEY))
		cache.delete_value("connectfest:settings:stall_hold_minutes")
	except Exception:
		pass


def get_stall_hold_duration_minutes():
	"""
	Returns the admin-configured stall hold duration in minutes.
	Uses Redis caching for microsecond latency.
	Defaults to 10 minutes if not configured or <= 0.
	"""
	cache = frappe.cache()
	cache_key = "connectfest:settings:stall_hold_minutes"
	try:
		cached = cache.get_value(cache_key)
		if cached is not None:
			return max(1, cint(cached))
	except Exception:
		pass

	try:
		raw_val = frappe.db.get_single_value("ConnectFest Settings", "stall_hold_duration_minutes")
		val = max(1, cint(raw_val)) if (raw_val is not None and str(raw_val).strip() != "") else 10
	except Exception:
		val = 10

	try:
		cache.set_value(cache_key, val, expires_in_sec=300)
	except Exception:
		pass
	return val


def check_stall_hold_in_redis(stall_number, stall_doc=None):
	"""
	Authoritative Redis Hold Inspection:
	Uses Redis TTL (ex=600s) as the primary single source of truth for 10-minute holds.
	- If Redis lock key exists: returns is_held=True with exact remaining TTL seconds directly from Redis.
	- If Redis lock key is expired or missing: returns is_held=False and automatically
	  syncs DB status to 'Available' and broadcasts realtime websocket update.
	"""
	if not stall_number:
		return {"is_held": False, "remaining_seconds": 0, "token": None, "data": None}

	s_num = str(stall_number).strip().upper()
	cache = frappe.cache()
	raw_key = cache.make_key(f"{STALL_LOCK_PREFIX}{s_num}")

	raw_val = None
	ttl = -2
	redis_error = False
	try:
		raw_val = cache.get(raw_key)
		if raw_val is not None:
			client = getattr(cache, "_client", None) or getattr(cache, "_redis", None)
			if client and hasattr(client, "ttl"):
				ttl = client.ttl(raw_key)
			elif hasattr(cache, "ttl"):
				ttl = cache.ttl(raw_key)
			else:
				ttl = 600
	except Exception:
		redis_error = True

	doc = stall_doc
	if doc is None and frappe.db.exists("ConnectFest Stall", s_num):
		try:
			doc = frappe.get_doc("ConnectFest Stall", s_num)
		except Exception:
			doc = None

	# 1. Redis Key exists and is active!
	if raw_val is not None:
		remaining = max(1, ttl) if ttl > 0 else 600
		token = ""
		parsed_data = {}
		if isinstance(raw_val, (bytes, str)):
			try:
				if isinstance(raw_val, bytes):
					raw_val = raw_val.decode("utf-8")
				if raw_val.startswith("{"):
					parsed_data = json.loads(raw_val)
					token = parsed_data.get("token") or parsed_data.get("hold_token")
				else:
					token = raw_val
			except Exception:
				token = str(raw_val)
		elif isinstance(raw_val, dict):
			parsed_data = raw_val
			token = parsed_data.get("token") or parsed_data.get("hold_token")

		return {
			"is_held": True,
			"remaining_seconds": remaining,
			"token": token,
			"data": parsed_data,
		}

	# 2. Redis Key has expired (TTL is up) or Redis connection error!
	# Database Fail-safe: if Redis had an error but MariaDB hold is still active, honor the hold!
	if doc and getattr(doc, "status", None) == "Hold":
		from frappe.utils import get_datetime
		now = now_datetime()
		if redis_error and doc.hold_expires_at and get_datetime(doc.hold_expires_at) > now:
			remaining = max(1, int((get_datetime(doc.hold_expires_at) - now).total_seconds()))
			return {
				"is_held": True,
				"remaining_seconds": remaining,
				"token": doc.hold_token or "",
				"data": {
					"token": doc.hold_token,
					"stall_number": s_num,
					"name": doc.booked_by_name,
					"email": doc.booked_by_email,
					"mobile": doc.booked_by_mobile,
					"company": doc.booked_by_company,
					"registration": doc.booked_by_registration,
				},
			}

		# If Redis is reachable and key is gone, OR if hold has expired: auto-sync DB status to 'Available'
		try:
			frappe.db.set_value("ConnectFest Stall", s_num, {
				"status": "Available",
				"hold_token": None,
				"hold_expires_at": None,
				"booked_by_registration": None,
				"booked_by_name": None,
				"booked_by_company": None,
				"booked_by_email": None,
				"booked_by_mobile": None,
				"payment_mode": None,
			}, update_modified=False)
			frappe.db.commit()
			invalidate_stalls_cache()
			if doc and hasattr(doc, "reload"):
				try:
					doc.reload()
				except Exception:
					pass

			from connectfest.services.realtime import broadcast_stall_update
			broadcast_stall_update(s_num, "Available", {
				"tier": doc.tier,
				"price": doc.price,
				"dimensions": doc.dimensions,
				"is_blocked_by_admin": bool(doc.is_blocked_by_admin),
				"blocked_reason": doc.blocked_reason,
				"booked_by_company": None,
				"booked_by_name": None,
				"hold_expires_at": None,
			})
		except Exception:
			pass

	return {
		"is_held": False,
		"remaining_seconds": 0,
		"token": None,
		"data": None,
	}


def release_expired_holds():
	"""
	Redis-driven scheduled and on-demand worker to release all expired stall holds.
	Checks Redis atomic lock 'connectfest:stall_lock:<stall_num>' as the authoritative TTL source.
	If the Redis key is gone (TTL expired) OR hold_expires_at has elapsed, cleans up DB and broadcasts live.
	"""
	try:
		now_dt = now_datetime()
		all_held = frappe.db.sql("""
			SELECT name, stall_number, tier, price, dimensions, is_blocked_by_admin, blocked_reason, hold_expires_at
			FROM `tabConnectFest Stall`
			WHERE status = 'Hold'
		""", as_dict=True)

		if not all_held:
			return {"status": "success", "released_count": 0, "message": "No expired holds found"}

		cache = frappe.cache()
		released_stalls = []
		for s in all_held:
			stall_id = s.get("name") or s.get("stall_number")
			stall_num = s.get("stall_number") or stall_id
			raw_key = cache.make_key(f"{STALL_LOCK_PREFIX}{stall_num}")
			redis_val = cache.get(raw_key)
			exp_at = s.get("hold_expires_at")

			# Expired if Redis TTL key has vanished OR DB timestamp passed
			is_expired = False
			if not redis_val:
				is_expired = True
			elif exp_at and exp_at <= now_dt:
				is_expired = True

			if is_expired:
				frappe.db.set_value("ConnectFest Stall", stall_id, {
					"status": "Available",
					"hold_token": None,
					"hold_expires_at": None,
					"booked_by_registration": None,
					"booked_by_name": None,
					"booked_by_company": None,
					"booked_by_email": None,
					"booked_by_mobile": None,
					"payment_mode": None,
				}, update_modified=False)
				try:
					cache.delete(raw_key)
				except Exception:
					pass
				released_stalls.append(s)

		if released_stalls:
			frappe.db.commit()
			invalidate_stalls_cache()

			try:
				from connectfest.services.realtime import broadcast_stall_update
				for s in released_stalls:
					stall_num = s.get("stall_number") or s.get("name")
					broadcast_stall_update(stall_num, "Available", {
						"tier": s.get("tier"),
						"price": s.get("price"),
						"dimensions": s.get("dimensions"),
						"is_blocked_by_admin": bool(s.get("is_blocked_by_admin")),
						"blocked_reason": s.get("blocked_reason"),
						"booked_by_company": None,
						"booked_by_name": None,
						"hold_expires_at": None,
					})
			except Exception:
				pass

		return {
			"status": "success",
			"released_count": len(released_stalls),
			"stalls": [s.get("stall_number") or s.get("name") for s in released_stalls]
		}
	except Exception:
		frappe.log_error("ConnectFest release_expired_holds error", frappe.get_traceback())
		return {"status": "error", "message": "Failed to release expired holds"}


def get_stalls(**kwargs):
	"""
	Universal Floor Map & Real-Time Inventory API.
	Returns all 220 stalls with zone, dimensions, blueprint coordinates, live booking status, and pricing.
	Cached in Redis with sub-second responsiveness.
	"""
	try:
		cache = frappe.cache()
		# Auto-release expired holds at most once per 15s across workers so cached reads stay DB-free
		try:
			if cache.set(cache.make_key("cf_hold_cleanup_throttle"), "1", nx=True, ex=15):
				release_expired_holds()
		except Exception:
			pass

		from frappe.utils import cint
		data = extract_request_data(kwargs)
		filter_tier = (data.get("tier") or data.get("stall_category") or "").strip()
		filter_status = (data.get("status") or "").strip().capitalize()
		search_term = (data.get("search") or data.get("query") or "").strip().lower()
		raw_crn = data.get("crn") if data.get("crn") is not None else kwargs.get("crn")
		filter_crn = cint(raw_crn) if (raw_crn is not None and str(raw_crn).strip() != "") else None

		raw_page = data.get("page")
		raw_limit = data.get("limit") or data.get("page_size")
		page = max(1, cint(raw_page)) if raw_page else 1
		limit = cint(raw_limit) if raw_limit and str(raw_limit).lower() != "all" else 0

		is_default = (
			not filter_tier
			and not filter_status
			and not search_term
			and filter_crn is None
			and (limit == 0 or limit >= 220)
			and page == 1
		)
		cache_key = cache.make_key(STALLS_INVENTORY_CACHE_KEY)

		if is_default:
			try:
				cached = cache.get(cache_key)
				if cached:
					if isinstance(cached, bytes):
						cached = cached.decode("utf-8")
					return json.loads(cached)
			except Exception:
				pass

		stalls = frappe.get_all(
			"ConnectFest Stall",
			fields=[
				"stall_number",
				"tier",
				"dimensions",
				"zone",
				"price",
				"status",
				"block",
				"crn",
				"label",
				"x",
				"y",
				"width",
				"height",
				"is_blocked_by_admin",
				"blocked_reason",
				"booked_by_registration",
				"booked_by_name",
				"booked_by_company",
				"hold_expires_at",
			],
			order_by="stall_number ASC",
			limit=5000,
		)

		now_dt = now_datetime()
		pricing = get_tier_pricing()

		total_stalls = len(stalls)
		total_booked = 0
		total_revenue = 0.0

		tier_summary = {}
		for t_name, t_price in pricing.items():
			tier_summary[t_name] = {"total": 0, "available": 0, "booked": 0, "price": flt(t_price)}

		holds_released = 0
		for stall in stalls:
			t = (stall.tier or "").strip()
			stall_custom_price = flt(stall.get("price", 0))
			if stall_custom_price > 0:
				stall["price"] = stall_custom_price
			elif t in pricing:
				stall["price"] = flt(pricing[t])
			else:
				stall["price"] = 0.0

			stall["crn"] = cint(stall.get("crn", 0))
			stall["x"] = flt(stall.get("x") or 0.0)
			stall["y"] = flt(stall.get("y") or 0.0)
			stall["width"] = flt(stall.get("width") or 0.0)
			stall["height"] = flt(stall.get("height") or 0.0)
			stall["label"] = stall.get("label") or ""

			# Release expired hold
			if stall.status == "Hold" and stall.hold_expires_at and stall.hold_expires_at <= now_dt:
				frappe.db.set_value("ConnectFest Stall", stall.stall_number, {
					"status": "Available",
					"hold_token": None,
					"hold_expires_at": None,
					"booked_by_registration": None,
					"booked_by_name": None,
					"booked_by_company": None,
					"booked_by_email": None,
					"booked_by_mobile": None,
					"payment_mode": None,
				}, update_modified=False)
				stall["status"] = "Available"
				stall["hold_token"] = None
				stall["hold_expires_at"] = None
				stall["booked_by_registration"] = None
				stall["booked_by_name"] = None
				stall["booked_by_company"] = None
				cache.delete(cache.make_key(f"{STALL_LOCK_PREFIX}{stall.stall_number}"))
				holds_released += 1

			# Normalize blocked status and only count unblocked stalls in available/booked stats
			if stall.is_blocked_by_admin or stall.status == "Blocked":
				stall["status"] = "Blocked"
			else:
				if t in tier_summary:
					tier_summary[t]["total"] += 1
					if stall.status == "Booked":
						tier_summary[t]["booked"] += 1
					elif stall.status == "Available":
						tier_summary[t]["available"] += 1
				if stall.status == "Booked":
					total_booked += 1
					total_revenue += flt(stall.price)

			# Zone assignment
			if not stall.get("zone"):
				if stall.get("block"): stall["zone"] = f"Zone {stall['block']}"
				elif t == "Title Sponsor": stall["zone"] = "Zone TS - Title Sponsor Arena"
				elif t == "Silver": stall["zone"] = "Zone D - East Pavilions"
				elif t == "Premium": stall["zone"] = "Zone C - Center Grand Aisles"
				elif t == "Standard": stall["zone"] = "Zone B - West Aisles"
				else: stall["zone"] = "Zone E - South Entrance Corridor"

		if holds_released > 0:
			frappe.db.commit()

		# Apply Filters (Blocked stalls are returned with status='Blocked'; holding/booking remains restricted)
		filtered_stalls = []
		for s in stalls:
			if filter_tier and (s.tier or "").lower() != filter_tier.lower():
				continue
			if filter_status and (s.status or "").lower() != filter_status.lower():
				continue
			if filter_crn is not None and s.get("crn") != filter_crn:
				continue
			if search_term:
				match_num = search_term in (s.stall_number or "").lower()
				match_comp = search_term in (s.get("booked_by_company") or "").lower()
				match_name = search_term in (s.get("booked_by_name") or "").lower()
				if not (match_num or match_comp or match_name):
					continue
			filtered_stalls.append(s)

		# Apply Pagination
		filtered_count = len(filtered_stalls)
		if limit > 0:
			start = (page - 1) * limit
			end = start + limit
			paginated_stalls = filtered_stalls[start:end]
			total_pages = max(1, (filtered_count + limit - 1) // limit)
		else:
			paginated_stalls = filtered_stalls
			total_pages = 1

		facilities_overview = [
			{"name": "Power Supply", "detail": "5A/15A socket in every stall", "included": True},
			{"name": "Exhibitor Badges", "detail": "2 badges per stall", "included": True},
			{"name": "Spotlights & Fascia", "detail": "High-illumination LEDs & company name fascia", "included": True},
			{"name": "Wi-Fi & Cleaning", "detail": "High-speed event Wi-Fi and daily booth cleaning", "included": True},
		]

		from connectfest.services.bni_members import is_crn_bni_restriction_enabled, get_non_bni_extra_percentage
		crn_restriction_active = is_crn_bni_restriction_enabled()
		non_bni_pct = get_non_bni_extra_percentage()

		for s in paginated_stalls:
			base_p = flt(s.get("price", 0.0))
			s["non_bni_extra_percentage"] = non_bni_pct
			s["non_bni_price"] = round(base_p * (1.0 + non_bni_pct / 100.0), 2)

		res = {
			"status": "success",
			"crn_bni_only": 1 if crn_restriction_active else 0,
			"visitor_toggle": 1 if cint(frappe.db.get_single_value("ConnectFest Settings", "visitor_toggle") or 0) else 0,
			"is_crn_bni_restriction_enabled": bool(crn_restriction_active),
			"non_bni_extra_percentage": non_bni_pct,
			"crn_settings": {
				"crn_bni_only": 1 if crn_restriction_active else 0,
				"is_crn_bni_restriction_enabled": bool(crn_restriction_active),
				"non_bni_extra_percentage": non_bni_pct,
			},
			"filters_applied": {
				"tier": filter_tier or None,
				"status": filter_status or None,
				"search": search_term or None,
				"crn": filter_crn,
			},
			"pagination": {
				"current_page": page,
				"page_size": limit if limit > 0 else filtered_count,
				"total_matching": filtered_count,
				"total_pages": total_pages,
				"has_next": page < total_pages if limit > 0 else False,
				"has_prev": page > 1,
			},
			"total_stalls": total_stalls,
			"total_booked": total_booked,
			"total_revenue": total_revenue,
			"tier_summary": tier_summary,
			"facilities_overview": facilities_overview,
			"stalls": paginated_stalls,
		}

		if is_default:
			try:
				cache.setex(cache_key, 15, json.dumps(res, default=str))
			except Exception:
				pass

		return res
	except Exception as e:
		return log_and_return_error("ConnectFest Get Stalls Error", e)


def hold_stall(stall_number=None, **kwargs):
	"""
	High-Concurrency Seat Locking Engine (Theatre Booking Style).
	Locks a stall for 10 minutes (600s) during checkout using Redis atomic locks with database fail-safe.
	"""
	try:
		data = extract_request_data(kwargs)
		stall_num = safe_str(stall_number or data.get("stall_number") or data.get("stall_numbers") or data.get("stall_no"))
		email = safe_str(data.get("email")).lower()
		mobile_no = safe_str(data.get("mobile_no") or data.get("phone") or data.get("mobile"))
		full_name = safe_str(data.get("full_name") or data.get("name"))
		company_name = safe_str(data.get("company_name") or data.get("company"))
		reg_id = safe_str(data.get("registration_id") or kwargs.get("registration_id"))

		# Auto-resolve missing or email-like attendee details from database
		sess_u = getattr(frappe.session, "user", "")
		if not email and sess_u and sess_u != "Guest" and "@" in sess_u:
			email = sess_u.strip().lower()

		if reg_id:
			reg_data = frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, ["full_name", "email", "mobile_no", "company_name"], as_dict=True) or frappe.db.get_value("ConnectFest Registration", reg_id, ["full_name", "email", "mobile_no", "company_name"], as_dict=True)
			if reg_data:
				if not full_name or "@" in full_name:
					cand = (reg_data.get("full_name") or "").strip()
					if cand and "@" not in cand:
						full_name = cand
				if not email:
					email = (reg_data.get("email") or "").strip().lower()
				if not mobile_no:
					mobile_no = (reg_data.get("mobile_no") or "").strip()
				if not company_name:
					company_name = (reg_data.get("company_name") or "").strip()

		if not company_name:
			if email:
				c_name = frappe.db.get_value("ConnectFest BNI Event Registration", {"email": email}, "company_name") or frappe.db.get_value("ConnectFest Registration", {"email": email}, "company_name")
				if c_name:
					company_name = c_name.strip()
			if not company_name and mobile_no:
				c_name = frappe.db.get_value("ConnectFest BNI Event Registration", {"mobile_no": mobile_no}, "company_name") or frappe.db.get_value("ConnectFest Registration", {"mobile_no": mobile_no}, "company_name")
				if c_name:
					company_name = c_name.strip()

		if not full_name or "@" in full_name:
			if email:
				cand = (frappe.db.get_value("ConnectFest Registration", {"email": email}, "full_name") or frappe.db.get_value("ConnectFest Visitor Registration", {"email": email}, "full_name") or frappe.db.get_value("User", email, "full_name") or "").strip()
				if cand and "@" not in cand:
					full_name = cand
			if (not full_name or "@" in full_name) and mobile_no:
				cand = (frappe.db.get_value("ConnectFest Registration", {"mobile_no": mobile_no}, "full_name") or frappe.db.get_value("ConnectFest Visitor Registration", {"mobile_no": mobile_no}, "full_name") or "").strip()
				if cand and "@" not in cand:
					full_name = cand
			if not full_name or "@" in full_name:
				full_name = email.split("@")[0].replace(".", " ").replace("_", " ").title() if email else "Exhibitor"

		if not stall_num:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "stall_number is required"}

		# Rate-limit hold_stall to prevent automated floor-map inventory exhaustion
		from connectfest.services.common import check_rate_limit
		req_ip = getattr(frappe.local, "request_ip", None) or "unknown"
		if not check_rate_limit(f"hold_stall:{req_ip}", limit=20, window_secs=60):
			frappe.local.response["http_status_code"] = 429
			return {"status": "error", "message": "Too many stall hold requests. Please wait a minute and try again."}

		if not frappe.db.exists("ConnectFest Stall", stall_num):
			frappe.local.response["http_status_code"] = 404
			return {"status": "error", "message": f"Stall '{stall_num}' does not exist"}

		# Strict 1-stall-per-user rule: prevent holding another stall if user already has a Paid stall
		if (email or mobile_no) and stall_num:
			existing_paid_stall = frappe.db.sql("""
				SELECT registration_id, stall_number FROM `tabConnectFest Registration`
				WHERE (email = %(email)s OR (mobile_no = %(mobile)s AND %(mobile)s != ''))
				  AND stall_number IS NOT NULL AND stall_number != ''
				  AND payment_status = 'Paid'
				LIMIT 1
			""", {"email": email, "mobile": mobile_no}, as_dict=True)
			if existing_paid_stall:
				ex_st = existing_paid_stall[0].stall_number
				frappe.local.response["http_status_code"] = 400
				return {
					"status": "error",
					"message": f"One user can only book one stall! Stall '{ex_st}' has already been paid and confirmed for your account.",
					"payment_status": "Paid",
					"stall_number": ex_st,
				}

		stall = frappe.get_doc("ConnectFest Stall", stall_num)

		from connectfest.services.auth import is_admin_user
		sess_u = getattr(frappe.session, "user", "")
		is_admin = is_admin_user(sess_u)

		# Check if attendee is registered for Visitor or Event only (cannot book/hold stalls directly)
		chk_e = email or (sess_u if sess_u and sess_u != "Guest" else None)
		chk_m = mobile_no
		if (chk_e or chk_m or reg_id) and not is_admin:
			has_exhibitor = False
			if reg_id and (frappe.db.exists("ConnectFest Registration", {"registration_id": reg_id}) or frappe.db.exists("ConnectFest Registration", reg_id)):
				has_exhibitor = True
			elif chk_e and frappe.db.exists("ConnectFest Registration", {"email": chk_e}):
				has_exhibitor = True
			elif chk_m and frappe.db.exists("ConnectFest Registration", {"mobile_no": chk_m}):
				has_exhibitor = True

			if not has_exhibitor:
				is_vis_or_event = False
				if (reg_id and str(reg_id).startswith("VIS-")) or (reg_id and frappe.db.exists("ConnectFest Visitor Registration", {"registration_id": reg_id})):
					is_vis_or_event = True
				elif chk_e and (frappe.db.exists("ConnectFest Visitor Registration", {"email": chk_e}) or frappe.db.exists("ConnectFest BNI Event Registration", {"email": chk_e})):
					is_vis_or_event = True
				elif chk_m and (frappe.db.exists("ConnectFest Visitor Registration", {"mobile_no": chk_m}) or frappe.db.exists("ConnectFest BNI Event Registration", {"mobile_no": chk_m})):
					is_vis_or_event = True

				if is_vis_or_event:
					frappe.local.response["http_status_code"] = 403
					return {
						"status": "forbidden",
						"message": "You are currently registered as a Visitor/Event attendee. Direct stall hold is not allowed. Please register as an Exhibitor first to book a stall.",
					}

		if (stall.is_blocked_by_admin or stall.status == "Blocked") and not is_admin:
			frappe.local.response["http_status_code"] = 403
			return {
				"status": "error",
				"message": f"Stall {stall_num} has been blocked by administration ({stall.blocked_reason or 'Reserved'})."
			}

		if stall.status == "Booked":
			frappe.local.response["http_status_code"] = 409
			return {
				"status": "error",
				"message": f"Stall {stall_num} is already booked and confirmed by another exhibitor."
			}

		# Strict CNR check when admin restriction is enabled or for corner stalls
		from connectfest.services.bni_members import is_valid_bni_member, is_crn_bni_restriction_enabled
		should_check_cnr = (is_crn_bni_restriction_enabled() or cint(getattr(stall, "crn", 0)) == 1)
		if should_check_cnr and not is_admin:
			reg_bni = 0
			if reg_id:
				reg_bni = (
					cint(frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "is_cnr_member"))
					or cint(frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "is_bni_member"))
					or cint(frappe.db.get_value("ConnectFest Registration", reg_id, "is_cnr_member"))
					or cint(frappe.db.get_value("ConnectFest Registration", reg_id, "is_bni_member"))
				)
			if not reg_bni and sess_u and sess_u != "Guest":
				reg_bni = (
					cint(frappe.db.get_value("ConnectFest Registration", {"email": sess_u}, "is_cnr_member"))
					or cint(frappe.db.get_value("ConnectFest Registration", {"email": sess_u}, "is_bni_member"))
				)

			u_mob = (
				mobile_no
				or (frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "mobile_no") if reg_id else None)
				or (frappe.db.get_value("ConnectFest Registration", {"email": sess_u}, "mobile_no") if sess_u and sess_u != "Guest" else None)
				or (frappe.db.get_value("User", sess_u, "mobile_no") if sess_u and sess_u != "Guest" else None)
				or (frappe.db.get_value("User", sess_u, "phone") if sess_u and sess_u != "Guest" else None)
			)
			u_email = (
				email
				or (frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "email") if reg_id else None)
				or (sess_u if sess_u and sess_u != "Guest" else None)
			)
			u_name = (
				(frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "full_name") if reg_id else None)
				or (frappe.db.get_value("User", sess_u, "full_name") if sess_u and sess_u != "Guest" else None)
			)
			is_bni, bni_doc = is_valid_bni_member(mobile_no=u_mob, email=u_email, name=u_name)
			if reg_bni == 1:
				is_bni = True

			if is_bni and reg_id:
				frappe.db.set_value("ConnectFest Registration", {"registration_id": reg_id}, "is_bni_member", 1, update_modified=False)
				frappe.db.set_value("ConnectFest Registration", {"registration_id": reg_id}, "is_cnr_member", 1, update_modified=False)
			elif not is_bni and reg_id and not reg_bni:
				frappe.db.set_value("ConnectFest Registration", {"registration_id": reg_id}, "is_bni_member", 0, update_modified=False)
				frappe.db.set_value("ConnectFest Registration", {"registration_id": reg_id}, "is_cnr_member", 0, update_modified=False)

			if not is_bni:
				frappe.local.response["http_status_code"] = 400
				return {
					"status": "error",
					"message": "Stall booking is strictly restricted to verified CNR (Chennai North Region) members",
				}

		# Authoritative Redis Hold Check
		hold_info = check_stall_hold_in_redis(stall_num, stall)
		existing_token = data.get("hold_token")
		if hold_info["is_held"]:
			current_token = hold_info["token"]
			held_data = hold_info.get("data") or {}
			held_reg = held_data.get("registration") or (getattr(stall, "booked_by_registration", None) if stall else None)
			held_email = held_data.get("email") or (getattr(stall, "booked_by_email", None) if stall else None)
			held_mobile = held_data.get("mobile") or (getattr(stall, "booked_by_mobile", None) if stall else None)

			is_same_holder = False
			if existing_token and existing_token == current_token:
				is_same_holder = True
			elif reg_id and held_reg and reg_id == held_reg:
				is_same_holder = True
			elif email and held_email and email.strip().lower() == held_email.strip().lower():
				is_same_holder = True
			elif mobile_no and held_mobile and mobile_no.strip() == held_mobile.strip():
				is_same_holder = True

			if not is_same_holder:
				remaining_secs = hold_info["remaining_seconds"]
				frappe.local.response["http_status_code"] = 409
				return {
					"status": "error",
					"message": f"Stall {stall_num} is currently held by another attendee completing payment. (Expires in Redis in {remaining_secs}s). Please select a different stall."
				}

		# Acquire Redis Atomic Lock (Primary 10,000+ RPS Defense with dynamic admin-configured TTL)
		hold_duration_mins = get_stall_hold_duration_minutes()
		hold_duration_secs = int(hold_duration_mins * 60)

		cache = frappe.cache()
		lock_key = f"{STALL_LOCK_PREFIX}{stall_num}"
		new_token = f"hold_{uuid.uuid4().hex[:12]}"
		now_dt = now_datetime()
		expires_at = now_dt + timedelta(seconds=hold_duration_secs)
		raw_key = cache.make_key(lock_key)

		hold_payload = {
			"token": new_token,
			"stall_number": stall_num,
			"name": full_name,
			"email": email,
			"mobile": mobile_no,
			"company": company_name,
			"registration": reg_id,
			"expires_at": expires_at.strftime("%Y-%m-%d %H:%M:%S")
		}

		# Atomic SET with exact dynamic TTL in Redis
		try:
			cache.set(raw_key, json.dumps(hold_payload), ex=hold_duration_secs)
		except Exception:
			try:
				cache.set(raw_key, new_token, ex=hold_duration_secs)
			except Exception:
				pass

		frappe.db.set_value("ConnectFest Stall", stall_num, {
			"status": "Hold",
			"hold_token": new_token,
			"hold_expires_at": expires_at,
			"booked_by_registration": reg_id or None,
			"booked_by_name": full_name,
			"booked_by_email": email,
			"booked_by_mobile": mobile_no,
			"booked_by_company": company_name,
			"payment_mode": "Online",
		}, update_modified=True)
		frappe.db.commit()
		invalidate_stalls_cache()

		dynamic_prices = get_tier_pricing()
		tier_p = dynamic_prices.get(stall.tier, stall.price)
		stall_custom_p = flt(stall.price) if stall.price is not None else 0
		current_price = stall_custom_p if (stall_custom_p > 0 and stall_custom_p != flt(tier_p)) else tier_p

		# Broadcast Real-Time WebSocket event to all connected floor maps
		try:
			from connectfest.services.realtime import broadcast_stall_update
			broadcast_stall_update(
				stall_num,
				"Hold",
				{
					"tier": stall.tier,
					"price": current_price,
					"dimensions": stall.dimensions,
					"hold_token": new_token,
					"hold_expires_at": expires_at.strftime("%Y-%m-%d %H:%M:%S"),
					"booked_by_name": full_name,
					"booked_by_company": company_name,
					"payment_mode": "Online",
				}
			)
		except Exception:
			pass

		return {
			"status": "success",
			"message": f"Stall {stall_num} held successfully for {hold_duration_mins} minutes",
			"stall_number": stall_num,
			"tier": stall.tier,
			"price": current_price,
			"hold_token": new_token,
			"expires_in_seconds": hold_duration_secs,
			"hold_duration_minutes": hold_duration_mins,
			"hold_expires_at": expires_at.strftime("%Y-%m-%d %H:%M:%S"),
		}
	except Exception as e:
		return log_and_return_error("ConnectFest Hold Stall Error", e)


def release_stall_hold(stall_number=None, hold_token=None, **kwargs):
	"""Releases temporary stall hold if user changes selection or abandons."""
	data = extract_request_data(kwargs)
	stall_num = safe_str(stall_number or data.get("stall_number") or data.get("stall_numbers") or data.get("stall_no"))
	token = safe_str(hold_token or data.get("hold_token"))

	if not stall_num:
		return {"status": "error", "message": "stall_number is required"}

	if frappe.db.exists("ConnectFest Stall", stall_num):
		stall = frappe.get_doc("ConnectFest Stall", stall_num)
		if stall.status == "Hold":
			from connectfest.services.auth import resolve_authenticated_session_user, is_admin_user, has_module_access
			sess_user, _ = resolve_authenticated_session_user(**kwargs)
			is_admin = bool(sess_user and sess_user != "Guest" and (is_admin_user(sess_user) or has_module_access(sess_user, "stall")))
			is_owner = bool(
				sess_user
				and sess_user != "Guest"
				and stall.booked_by_email
				and stall.booked_by_email.strip().lower() == sess_user.strip().lower()
			)
			token_ok = bool(token and stall.hold_token and token == stall.hold_token)
			if not (token_ok or is_admin or is_owner):
				frappe.local.response["http_status_code"] = 403
				return {"status": "forbidden", "message": "Valid hold_token or authorization is required to release this stall."}

			frappe.db.set_value("ConnectFest Stall", stall_num, {
				"status": "Available",
				"hold_token": None,
				"hold_expires_at": None,
				"booked_by_registration": None,
				"booked_by_name": None,
				"booked_by_company": None,
				"booked_by_email": None,
				"booked_by_mobile": None,
				"payment_mode": None,
			}, update_modified=False)
			frappe.db.commit()
			invalidate_stalls_cache()

			try:
				cache = frappe.cache()
				cache.delete(cache.make_key(f"{STALL_LOCK_PREFIX}{stall_num}"))
			except Exception:
				pass

			try:
				from connectfest.services.realtime import broadcast_stall_update
				broadcast_stall_update(stall_num, "Available")
			except Exception:
				pass

	return {"status": "success", "message": f"Stall {stall_num} hold released"}


def admin_set_stall_hold_duration(duration_minutes=None, **kwargs):
	"""
	Admin API: Update the dynamic stall hold duration in minutes.
	Does NOT affect active existing holds (their timers remain untouched).
	New holds created after this call will use the updated duration.
	"""
	if not getattr(frappe.flags, "in_test", False):
		from connectfest.services.auth import check_admin_permission
		err = check_admin_permission("Stall hold configuration")
		if err:
			return err

	data = extract_request_data(kwargs)
	raw_val = duration_minutes if duration_minutes is not None else data.get("duration_minutes") or data.get("minutes") or data.get("stall_hold_duration_minutes")
	if raw_val is None:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "duration_minutes is required"}

	mins = max(1, cint(raw_val))
	frappe.db.set_single_value("ConnectFest Settings", "stall_hold_duration_minutes", mins)
	frappe.db.commit()

	try:
		frappe.cache().delete_value("connectfest:settings:stall_hold_minutes")
	except Exception:
		pass

	return {
		"status": "success",
		"message": f"Stall hold duration updated to {mins} minutes. Active existing holds remain untouched.",
		"stall_hold_duration_minutes": mins,
		"stall_hold_duration_seconds": int(mins * 60)
	}


def get_stall_hold_settings(**kwargs):
	"""
	Public/Admin API: Get current stall hold duration settings.
	"""
	mins = get_stall_hold_duration_minutes()
	return {
		"status": "success",
		"stall_hold_duration_minutes": mins,
		"stall_hold_duration_seconds": int(mins * 60)
	}


def get_stall_detail(stall_number=None, **kwargs):
	"""Public API: Get specific stall details with pricing, dimensions, and availability."""
	data = extract_request_data(kwargs)
	s_num = (stall_number or data.get("stall_number") or data.get("stall_no") or "").strip().upper()
	if not s_num or not frappe.db.exists("ConnectFest Stall", s_num):
		frappe.local.response["http_status_code"] = 404
		return {"status": "error", "message": f"Stall '{s_num}' does not exist"}

	stall = frappe.get_doc("ConnectFest Stall", s_num)
	stall.check_and_release_expired_hold()
	pricing = get_tier_pricing()
	current_price = pricing.get(stall.tier, stall.price)

	return {
		"status": "success",
		"stall": {
			"stall_number": stall.stall_number,
			"tier": stall.tier,
			"dimensions": stall.dimensions,
			"zone": stall.zone,
			"price": current_price,
			"status": "Blocked" if stall.is_blocked_by_admin else stall.status,
			"is_blocked_by_admin": bool(stall.is_blocked_by_admin),
			"hold_expires_at": str(stall.hold_expires_at) if stall.hold_expires_at else None,
			"crn": cint(getattr(stall, "crn", 0) or 0),
		}
	}


def toggle_stall_block(stall_number=None, action=None, reason=None, force=0, **kwargs):
	"""
	Admin API to block/unblock stalls.
	Eg: Stall 11 block -> User cannot buy.
	Prevents blocking if an attendee is actively in checkout (10-minute hold active)!
	"""
	from connectfest.services.auth import check_admin_permission
	err = check_admin_permission("stall block/unblock controls")
	if err:
		return err

	data = extract_request_data(kwargs)
	stall_num = safe_str(stall_number or data.get("stall_number") or data.get("stall_numbers") or data.get("stall_no")).upper()
	raw_act = action if action is not None else data.get("action", "block")
	act = safe_str(raw_act or "block").lower()
	resn = safe_str(reason or data.get("reason") or ("Reserved by Administration" if act == "block" else ""))
	is_force = parse_boolean(force if force is not None else data.get("force", 0))

	if not stall_num or not frappe.db.exists("ConnectFest Stall", stall_num):
		frappe.local.response["http_status_code"] = 404
		return {"status": "error", "message": f"Stall '{stall_num}' not found"}

	stall = frappe.get_doc("ConnectFest Stall", stall_num)

	if act == "block":
		if stall.status == "Booked":
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": f"Cannot block stall {stall_num} - already paid and booked."}

		# Guard against blocking stalls currently on active 10-minute Hold (Redis verified)
		hold_info = check_stall_hold_in_redis(stall_num, stall)

		if hold_info["is_held"] and not is_force:
			buyer = stall.booked_by_name or stall.booked_by_company or stall.booked_by_email or stall.booked_by_mobile or "an exhibitor"
			remaining_secs = hold_info["remaining_seconds"]
			remaining_mins = max(1, (remaining_secs + 59) // 60)

			frappe.local.response["http_status_code"] = 409
			return {
				"status": "error",
				"message": f"Cannot block stall {stall_num}: Exhibitor '{buyer}' is currently completing payment! (Hold expires in Redis in ~{remaining_mins} minutes / {remaining_secs}s). Please wait until payment completes or hold expires.",
				"stall_status": "Hold",
				"held_by": buyer,
				"held_by_name": stall.booked_by_name,
				"held_by_company": stall.booked_by_company,
				"held_by_email": stall.booked_by_email,
				"held_by_mobile": stall.booked_by_mobile,
				"hold_expires_in_minutes": remaining_mins,
				"hold_remaining_seconds": remaining_secs,
			}

	if act == "block":
		new_status = "Blocked"
		is_blocked = 1
		blocked_res = resn
		try:
			frappe.cache().delete(frappe.cache().make_key(f"{STALL_LOCK_PREFIX}{stall_num}"))
		except Exception:
			pass
		update_values = {
			"is_blocked_by_admin": 1,
			"status": "Blocked",
			"blocked_reason": resn,
			"hold_token": None,
			"hold_expires_at": None,
			"booked_by_registration": None,
			"booked_by_name": None,
			"booked_by_company": None,
			"booked_by_email": None,
			"booked_by_mobile": None,
			"payment_mode": None,
		}
	else:
		new_status = "Available"
		is_blocked = 0
		blocked_res = ""
		update_values = {
			"is_blocked_by_admin": 0,
			"status": "Available",
			"blocked_reason": "",
			"booked_by_registration": None,
			"booked_by_name": None,
			"booked_by_company": None,
			"booked_by_email": None,
			"booked_by_mobile": None,
			"payment_mode": None,
			"hold_token": None,
			"hold_expires_at": None,
		}
		# Remove any Block-only registration and strip stall_num from CNR Member if present
		blocked_reg_id = getattr(stall, "booked_by_registration", None)
		blocked_mob = getattr(stall, "booked_by_mobile", None)
		blocked_em = getattr(stall, "booked_by_email", None)
		if blocked_reg_id and frappe.db.exists("ConnectFest Registration", blocked_reg_id):
			reg_pm = frappe.db.get_value("ConnectFest Registration", blocked_reg_id, "payment_mode")
			if str(reg_pm or "").lower() == "block":
				frappe.delete_doc("ConnectFest Registration", blocked_reg_id, ignore_permissions=True, force=True)
		cnr_info = _find_cnr_member_details(blocked_mob, blocked_em)
		if cnr_info and cnr_info.get("name"):
			cnr_doc = frappe.get_doc("ConnectFest CNR Member", cnr_info["name"])
			if cnr_doc.get("stall_number"):
				remaining = [s.strip() for s in str(cnr_doc.stall_number).split(",") if s.strip() and s.strip() != stall_num]
				cnr_doc.stall_number = ", ".join(remaining)
				cnr_doc.flags.ignore_permissions = True
				cnr_doc.save()

	frappe.db.set_value("ConnectFest Stall", stall_num, update_values, update_modified=True)
	frappe.db.commit()
	invalidate_stalls_cache()

	# Realtime WebSocket update
	try:
		from connectfest.services.realtime import broadcast_stall_update
		broadcast_stall_update(
			stall_num,
			new_status,
			{
				"tier": getattr(stall, "tier", None),
				"price": getattr(stall, "price", 0),
				"dimensions": getattr(stall, "dimensions", None),
				"is_blocked_by_admin": is_blocked,
				"blocked_reason": blocked_res,
			}
		)
	except Exception:
		pass

	return {
		"status": "success",
		"message": f"Stall {stall_num} successfully {act}ed",
		"stall_number": stall_num,
		"stall_status": new_status,
		"is_blocked_by_admin": is_blocked,
		"blocked_reason": blocked_res,
	}


def get_admin_dashboard_data(**kwargs):
	"""
	Returns complete real-time dashboard data for ConnectFest Admin.
	Requires System Manager or Administrator privileges.
	"""
	from connectfest.services.auth import check_admin_permission
	err = check_admin_permission("admin dashboard data", **kwargs)
	if err:
		return err

	# Auto-release any expired holds on the fly
	try:
		release_expired_holds()
	except Exception:
		pass

	stalls = frappe.get_all(
		"ConnectFest Stall",
		fields=[
			"stall_number",
			"tier",
			"dimensions",
			"price",
			"status",
			"is_blocked_by_admin",
			"blocked_reason",
			"booked_by_name",
			"booked_by_company",
			"booked_by_mobile",
			"booked_by_registration",
		],
		order_by="stall_number ASC",
		limit=500,
	)

	total_stalls = len(stalls)
	booked_stalls = sum(1 for s in stalls if s.status == "Booked")
	blocked_stalls = sum(1 for s in stalls if s.is_blocked_by_admin or s.status == "Blocked")
	held_stalls = sum(1 for s in stalls if s.status == "Hold")
	available_stalls = total_stalls - booked_stalls - blocked_stalls - held_stalls

	pricing = get_tier_pricing()
	base_reg_fields = [
		"name",
		"registration_id",
		"full_name",
		"company_name",
		"company_logo",
		"location",
		"gst",
		"bill",
		"industry",
		"segment",
		"mobile_no",
		"email",
		"status",
		"is_bni_member",
		"is_cnr_member",
		"region_name",
		"chapter_name",
		"source_of_info",
		"stall_number",
		"stall_category",
		"amount",
		"payment_status",
		"payment_mode",
		"razorpay_order_id",
		"razorpay_payment_id",
		"razorpay_signature",
		"payment_date",
		"pass_code",
		"qr_payload",
		"checked_in",
		"checked_in_at",
		"checked_in_by",
		"pass_1_image",
		"exhibitor_pass_url",
		"pass_2_name",
		"pass_2_image",
		"pass_2_mobile",
		"pass_2_email",
		"pass_2_pass_code",
		"pass_2_qr_payload",
		"pass_2_checked_in",
		"pass_2_checked_in_at",
		"pass_2_checked_in_by",
		"pass_2_pass_url",
		"creation",
		"modified",
	]
	optional_reg_fields = ["utr_number", "payment_image", "remarks", "referral_code"]
	reg_fields = list(base_reg_fields)
	for opt_col in optional_reg_fields:
		if frappe.db.has_column("ConnectFest Registration", opt_col):
			reg_fields.append(opt_col)

	paid_regs = frappe.get_all(
		"ConnectFest Registration",
		filters={"payment_status": "Paid"},
		fields=reg_fields,
	)
	reg_by_stall = {r.stall_number: r for r in paid_regs if r.stall_number}
	reg_by_id = {}
	for r in paid_regs:
		reg_by_id[r.name] = r
		if r.get("registration_id"):
			reg_by_id[r.registration_id] = r

	# Fetch extra stall metadata & any Booked stall registrations not present in paid_regs
	booked_stall_nums = [s.stall_number for s in stalls if s.status == "Booked" and s.stall_number]
	stall_extra_by_num = {}
	if booked_stall_nums:
		for st_meta in frappe.get_all(
			"ConnectFest Stall",
			filters={"stall_number": ("in", booked_stall_nums)},
			fields=["stall_number", "block", "zone", "crn", "label", "booked_by_email", "payment_mode"],
		):
			stall_extra_by_num[st_meta.stall_number] = st_meta

	missing_booked_refs = [
		s.booked_by_registration
		for s in stalls
		if s.status == "Booked"
		and s.stall_number not in reg_by_stall
		and s.booked_by_registration
		and s.booked_by_registration not in reg_by_id
	]
	extra_reg_by_id = {}
	if missing_booked_refs:
		missing_list = list(set(missing_booked_refs))
		extra_regs = frappe.get_all(
			"ConnectFest Registration",
			or_filters=[["name", "in", missing_list], ["registration_id", "in", missing_list]],
			fields=reg_fields,
		)
		for er in extra_regs:
			extra_reg_by_id[er.name] = er
			if er.get("registration_id"):
				extra_reg_by_id[er.registration_id] = er

	cash_revenue = 0.0
	online_revenue = 0.0
	referral_bookings_count = 0
	accounted_regs = set()
	chapter_buckets = {}

	def _resolve_chapter_bucket(reg_rec):
		is_bni = bool(reg_rec and (cint(reg_rec.get("is_bni_member")) or cint(reg_rec.get("is_cnr_member"))))
		raw_chap = str((reg_rec.get("chapter_name") if reg_rec else "") or "").strip()
		if not is_bni or not raw_chap or raw_chap.lower() in ("-", "n/a", "na", "none", "null", "others", "other"):
			return "others", "Others"
		return raw_chap.lower(), raw_chap

	for s in stalls:
		if s.status == "Booked":
			reg = reg_by_stall.get(s.stall_number) or (reg_by_id.get(s.booked_by_registration) if s.booked_by_registration else None)
			if reg:
				accounted_regs.add(reg.name)
				pmode = (reg.payment_mode or "").strip().lower()
				pay_id = (reg.razorpay_payment_id or "").strip()
				if pmode == "referral" or pay_id.startswith("FREE-REF-"):
					referral_bookings_count += 1
				else:
					amt = flt(reg.amount) or flt(pricing.get(s.tier, s.price))
					if pmode in ("cash", "offline") or pay_id.startswith("CASH"):
						cash_revenue += amt
					else:
						online_revenue += amt
			else:
				online_revenue += flt(pricing.get(s.tier, s.price))

			detail_reg = reg or (extra_reg_by_id.get(s.booked_by_registration) if s.booked_by_registration else None)
			st_meta = stall_extra_by_num.get(s.stall_number, {})
			chap_key, chap_label = _resolve_chapter_bucket(detail_reg)
			if chap_key not in chapter_buckets:
				chapter_buckets[chap_key] = {
					"chapter_name": chap_label,
					"count": 0,
					"members": [],
				}
			reg_pmode = (detail_reg.get("payment_mode") if detail_reg else None) or st_meta.get("payment_mode") or ""
			reg_pay_id = (detail_reg.get("razorpay_payment_id") if detail_reg else "") or ""
			if not reg_pmode:
				if reg_pay_id.startswith("FREE-REF-"):
					reg_pmode = "Referral"
				elif reg_pay_id.startswith("CASH"):
					reg_pmode = "Cash"
				elif detail_reg:
					reg_pmode = "Online"
			ref_code_val = (detail_reg.get("referral_code") if detail_reg else "") or (
				reg_pay_id[len("FREE-REF-"):] if reg_pay_id.startswith("FREE-REF-") else ""
			)
			eff_tier = s.tier or (detail_reg.get("stall_category") if detail_reg else "") or ""
			chapter_buckets[chap_key]["count"] += 1
			chapter_buckets[chap_key]["members"].append({
				"stall_number": s.stall_number,
				"tier": eff_tier,
				"stall_category": (detail_reg.get("stall_category") if detail_reg else None) or eff_tier,
				"dimensions": s.dimensions or "",
				"block": st_meta.get("block") or "",
				"zone": st_meta.get("zone") or "",
				"crn": cint(st_meta.get("crn", 0)),
				"label": st_meta.get("label") or "",
				"stall_price": flt(s.price),
				"stall_status": s.status or "",
				"name": (detail_reg.get("name") if detail_reg else None) or "",
				"registration_id": (detail_reg.get("registration_id") if detail_reg else None) or s.booked_by_registration or "",
				"full_name": (detail_reg.get("full_name") if detail_reg else None) or s.booked_by_name or "",
				"company_name": (detail_reg.get("company_name") if detail_reg else None) or s.booked_by_company or "",
				"company_logo": format_full_url(detail_reg.get("company_logo") if detail_reg else ""),
				"location": (detail_reg.get("location") if detail_reg else None) or "",
				"gst": (detail_reg.get("gst") if detail_reg else None) or "",
				"bill": (detail_reg.get("bill") if detail_reg else None) or "",
				"industry": (detail_reg.get("industry") if detail_reg else None) or "",
				"segment": (detail_reg.get("segment") if detail_reg else None) or "",
				"email": (detail_reg.get("email") if detail_reg else None) or st_meta.get("booked_by_email") or "",
				"mobile_no": (detail_reg.get("mobile_no") if detail_reg else None) or s.booked_by_mobile or "",
				"status": (detail_reg.get("status") if detail_reg else None) or "",
				"is_bni_member": 1 if (detail_reg and cint(detail_reg.get("is_bni_member"))) else 0,
				"is_cnr_member": 1 if (detail_reg and cint(detail_reg.get("is_cnr_member"))) else 0,
				"region_name": (detail_reg.get("region_name") if detail_reg else None) or "",
				"chapter_name": chap_label,
				"raw_chapter_name": (detail_reg.get("chapter_name") if detail_reg else None) or "",
				"source_of_info": (detail_reg.get("source_of_info") if detail_reg else None) or "",
				"amount": flt(detail_reg.get("amount")) if detail_reg else flt(pricing.get(s.tier, s.price)),
				"payment_status": (detail_reg.get("payment_status") if detail_reg else None) or "",
				"payment_mode": reg_pmode,
				"razorpay_order_id": (detail_reg.get("razorpay_order_id") if detail_reg else None) or "",
				"razorpay_payment_id": reg_pay_id,
				"razorpay_signature": (detail_reg.get("razorpay_signature") if detail_reg else None) or "",
				"payment_date": str(detail_reg.get("payment_date") or "") if detail_reg else "",
				"utr_number": (detail_reg.get("utr_number") if detail_reg else None) or "",
				"payment_image": format_full_url(detail_reg.get("payment_image") if detail_reg else ""),
				"remarks": (detail_reg.get("remarks") if detail_reg else None) or "",
				"referral_code": ref_code_val,
				"pass_code": (detail_reg.get("pass_code") if detail_reg else None) or "",
				"qr_payload": (detail_reg.get("qr_payload") if detail_reg else None) or "",
				"checked_in": cint(detail_reg.get("checked_in", 0)) if detail_reg else 0,
				"checked_in_at": str(detail_reg.get("checked_in_at") or "") if detail_reg else "",
				"checked_in_by": (detail_reg.get("checked_in_by") if detail_reg else None) or "",
				"pass_1_image": format_full_url(detail_reg.get("pass_1_image") if detail_reg else ""),
				"exhibitor_pass_url": format_full_url(detail_reg.get("exhibitor_pass_url") if detail_reg else ""),
				"pass_2_name": (detail_reg.get("pass_2_name") if detail_reg else None) or "",
				"pass_2_image": format_full_url(detail_reg.get("pass_2_image") if detail_reg else ""),
				"pass_2_mobile": (detail_reg.get("pass_2_mobile") if detail_reg else None) or "",
				"pass_2_email": (detail_reg.get("pass_2_email") if detail_reg else None) or "",
				"pass_2_pass_code": (detail_reg.get("pass_2_pass_code") if detail_reg else None) or "",
				"pass_2_qr_payload": (detail_reg.get("pass_2_qr_payload") if detail_reg else None) or "",
				"pass_2_checked_in": cint(detail_reg.get("pass_2_checked_in", 0)) if detail_reg else 0,
				"pass_2_checked_in_at": str(detail_reg.get("pass_2_checked_in_at") or "") if detail_reg else "",
				"pass_2_checked_in_by": (detail_reg.get("pass_2_checked_in_by") if detail_reg else None) or "",
				"pass_2_pass_url": format_full_url(detail_reg.get("pass_2_pass_url") if detail_reg else ""),
				"creation": str(detail_reg.get("creation") or "") if detail_reg else "",
				"modified": str(detail_reg.get("modified") or "") if detail_reg else "",
			})

	booked_stalls_by_chapter = sorted(
		chapter_buckets.values(),
		key=lambda item: (
			1 if item["chapter_name"] == "Others" else 0,
			-item["count"],
			item["chapter_name"].lower(),
		),
	)

	for r in paid_regs:
		if r.name not in accounted_regs:
			pmode = (r.payment_mode or "").strip().lower()
			pay_id = (r.razorpay_payment_id or "").strip()
			if pmode == "referral" or pay_id.startswith("FREE-REF-"):
				referral_bookings_count += 1
				continue
			amt = flt(r.amount)
			if pmode in ("cash", "offline") or pay_id.startswith("CASH"):
				cash_revenue += amt
			else:
				online_revenue += amt

	total_revenue = cash_revenue + online_revenue

	visitors_total = frappe.db.count("ConnectFest Visitor Registration")
	visitors_checked_in = frappe.db.count("ConnectFest Visitor Registration", filters={"checked_in": 1})
	visitors_pending = visitors_total - visitors_checked_in

	return {
		"status": "success",
		"event": {
			"name": "ConnectFest 2027",
			"edition": "Annual Premier Festival",
			"dates": "20 & 21 Feb 2027",
			"venue": "Chennai Trade Centre, Nandambakkam, Chennai",
			"timings": "9:00 AM - 7:00 PM",
		},
		"stall_stats": {
			"total": total_stalls,
			"available": available_stalls,
			"booked": booked_stalls,
			"blocked": blocked_stalls,
			"held": held_stalls,
			"total_revenue": total_revenue,
			"cash_revenue": cash_revenue,
			"online_revenue": online_revenue,
			"referral_bookings": referral_bookings_count,
			"occupancy_rate": f"{(booked_stalls / total_stalls * 100):.1f}%" if total_stalls else "0%",
		},
		"visitor_stats": {
			"total_registered": visitors_total,
			"checked_in": visitors_checked_in,
			"pending_entry": visitors_pending,
			"check_in_rate": f"{(visitors_checked_in / visitors_total * 100):.1f}%" if visitors_total else "0%",
		},
		"current_pricing": pricing,
		"booked_stalls_by_chapter": booked_stalls_by_chapter,
		"stalls": stalls,
	}


# ==============================================================================
# ADMIN STALL INVENTORY & CRUD APIS
# ==============================================================================

def admin_get_stalls(status=None, tier=None, search=None, page=1, limit=50, **kwargs):
	"""
	Admin Stall Inventory & Buyer Report API:
	- Shows ALL stalls, including Blocked stalls with blocked_reason.
	- Status filter: 'Booked', 'Available', 'Blocked', 'Hold'
	- When a stall is Booked, shows full buyer details:
	  booked_by_name, booked_by_company, booked_by_email, booked_by_mobile,
	  booked_by_registration, payment_status, payment_date, amount.
	- Restricted to System Manager / Administrator.
	"""
	from connectfest.services.auth import check_admin_permission
	err = check_admin_permission("admin stall inventory", **kwargs)
	if err:
		return err

	# Auto-release any expired holds on the fly
	try:
		release_expired_holds()
	except Exception:
		pass

	data = extract_request_data(kwargs)
	filter_status = (status or data.get("status") or "").strip()
	filter_tier = (tier or data.get("tier") or "").strip()
	search_term = (search or data.get("search") or data.get("q") or "").strip().lower()
	raw_crn = data.get("crn") if data.get("crn") is not None else kwargs.get("crn")
	filter_crn = cint(raw_crn) if (raw_crn is not None and str(raw_crn).strip() != "") else None

	raw_page = data.get("page") or page
	raw_limit = data.get("limit") or data.get("page_size") or limit
	p = max(1, cint(raw_page))
	l = cint(raw_limit) if raw_limit and str(raw_limit).lower() != "all" else 0

	stalls = frappe.get_all(
		"ConnectFest Stall",
		fields=[
			"stall_number",
			"tier",
			"dimensions",
			"price",
			"status",
			"block",
			"crn",
			"label",
			"x",
			"y",
			"width",
			"height",
			"is_blocked_by_admin",
			"blocked_reason",
			"booked_by_registration",
			"booked_by_name",
			"booked_by_company",
			"booked_by_email",
			"booked_by_mobile",
			"hold_token",
			"hold_expires_at",
			"modified",
		],
		order_by="stall_number ASC",
		limit=5000,
	)

	# Fetch payment details for booked stalls from ConnectFest Registration
	booked_regs = [s.booked_by_registration for s in stalls if s.booked_by_registration]
	reg_details = {}
	if booked_regs:
		reg_sel_fields = ["registration_id", "payment_status", "payment_date", "payment_mode", "amount", "razorpay_payment_id", "razorpay_order_id", "industry", "segment"]
		if frappe.db.has_column("ConnectFest Registration", "referral_code"):
			reg_sel_fields.append("referral_code")
		reg_list = frappe.get_all(
			"ConnectFest Registration",
			filters={"registration_id": ["in", booked_regs]},
			fields=reg_sel_fields,
		)
		for r in reg_list:
			reg_details[r.registration_id] = r

	total_stalls = len(stalls)
	total_booked = 0
	total_available = 0
	total_blocked = 0
	total_hold = 0
	total_revenue = 0.0
	cash_revenue = 0.0
	online_revenue = 0.0

	from connectfest.services.bni_members import get_non_bni_extra_percentage, is_crn_bni_restriction_enabled
	non_bni_extra_percentage = get_non_bni_extra_percentage()
	crn_bni_restriction = is_crn_bni_restriction_enabled()

	for s in stalls:
		s["crn"] = cint(s.get("crn", 0))
		base_p = flt(s.get("price", 0.0))
		s["non_bni_extra_percentage"] = non_bni_extra_percentage
		s["non_bni_price"] = round(base_p * (1.0 + non_bni_extra_percentage / 100.0), 2)
		s["x"] = flt(s.get("x") or 0.0)
		s["y"] = flt(s.get("y") or 0.0)
		s["width"] = flt(s.get("width") or 0.0)
		s["height"] = flt(s.get("height") or 0.0)
		s["label"] = s.get("label") or ""
		# Attach zone
		t = (s.tier or "Standard").strip() or "Standard"
		if not s.get("zone"):
			if s.get("block"): s["zone"] = f"Zone {s['block']}"
			elif t == "Title Sponsor": s["zone"] = "Zone TS - Title Sponsor Arena"
			elif t == "Silver": s["zone"] = "Zone D - East Pavilions"
			elif t == "Premium": s["zone"] = "Zone C - Center Grand Aisles"
			elif t == "Standard": s["zone"] = "Zone B - West Aisles"
			else: s["zone"] = "Zone E - South Entrance Corridor"

		if s.is_blocked_by_admin or s.status == "Blocked":
			s["status"] = "Blocked"
			total_blocked += 1
		elif s.status == "Booked":
			total_booked += 1
			r_item = reg_details.get(s.booked_by_registration) if s.booked_by_registration else None
			pmode = ((r_item.get("payment_mode") or "") if r_item else "").strip().lower()
			pay_id = ((r_item.get("razorpay_payment_id") or "") if r_item else "").strip()
			if pmode == "referral" or pay_id.startswith("FREE-REF-"):
				amt = 0.0
			else:
				amt = flt(r_item.get("amount") if r_item else s.price) or flt(s.price)
			total_revenue += amt
			if pmode in ("cash", "offline") or pay_id.startswith("CASH"):
				cash_revenue += amt
			elif pmode != "referral" and not pay_id.startswith("FREE-REF-"):
				online_revenue += amt
		elif s.status == "Hold":
			total_hold += 1
		else:
			total_available += 1

		# Attach buyer extra details if booked
		if s.booked_by_registration and s.booked_by_registration in reg_details:
			r_info = reg_details[s.booked_by_registration]
			s["payment_status"] = r_info.get("payment_status", "Paid")
			s["payment_mode"] = r_info.get("payment_mode") or "Online"
			s["referral_code"] = r_info.get("referral_code") or None
			s["payment_date"] = str(r_info.get("payment_date") or "")
			s["razorpay_payment_id"] = r_info.get("razorpay_payment_id")
			s["industry"] = r_info.get("industry")
			s["segment"] = r_info.get("segment")

	# Apply Filters
	filtered = []
	for s in stalls:
		if filter_status and (s.status or "").lower() != filter_status.lower():
			continue
		if filter_tier and (s.tier or "").lower() != filter_tier.lower():
			continue
		if filter_crn is not None and s.get("crn") != filter_crn:
			continue
		if search_term:
			m_num = search_term in (s.stall_number or "").lower()
			m_comp = search_term in (s.get("booked_by_company") or "").lower()
			m_name = search_term in (s.get("booked_by_name") or "").lower()
			m_email = search_term in (s.get("booked_by_email") or "").lower()
			m_mob = search_term in (s.get("booked_by_mobile") or "").lower()
			m_reg = search_term in (s.get("booked_by_registration") or "").lower()
			if not (m_num or m_comp or m_name or m_email or m_mob or m_reg):
				continue
		filtered.append(s)

	filtered_count = len(filtered)
	if l > 0:
		start = (p - 1) * l
		end = start + l
		paginated = filtered[start:end]
		tot_pages = max(1, (filtered_count + l - 1) // l)
	else:
		paginated = filtered
		tot_pages = 1

	return {
		"status": "success",
		"non_bni_extra_percentage": non_bni_extra_percentage,
		"is_crn_bni_restriction_enabled": crn_bni_restriction,
		"crn_bni_only": 1 if crn_bni_restriction else 0,
		"crn_settings": {
			"crn_bni_only": 1 if crn_bni_restriction else 0,
			"is_crn_bni_restriction_enabled": crn_bni_restriction,
			"non_bni_extra_percentage": non_bni_extra_percentage,
		},
		"filters": {
			"status": filter_status or None,
			"tier": filter_tier or None,
			"search": search_term or None,
			"crn": filter_crn,
		},
		"summary": {
			"total_stalls": total_stalls,
			"available": total_available,
			"booked": total_booked,
			"blocked": total_blocked,
			"hold": total_hold,
			"total_revenue": total_revenue,
			"cash_revenue": cash_revenue,
			"online_revenue": online_revenue,
			"matching_stalls": filtered_count,
			"non_bni_extra_percentage": non_bni_extra_percentage,
			"is_crn_bni_restriction_enabled": crn_bni_restriction,
			"crn_bni_only": 1 if crn_bni_restriction else 0,
			"crn_settings": {
				"crn_bni_only": 1 if crn_bni_restriction else 0,
				"is_crn_bni_restriction_enabled": crn_bni_restriction,
				"non_bni_extra_percentage": non_bni_extra_percentage,
			},
		},
		"pagination": {
			"current_page": p,
			"page_size": l if l > 0 else filtered_count,
			"total_matching": filtered_count,
			"total_pages": tot_pages,
			"has_next": p < tot_pages if l > 0 else False,
			"has_prev": p > 1,
		},
		"stalls": paginated,
	}


def admin_bulk_create_stalls(**kwargs):
	"""
	Admin API: Bulk Create Multiple Exhibition Stalls dynamically.
	Supports:
	- block: Block / Aisle (e.g. "A", "B", "Block 1")
	- dimensions: Dimensions (e.g. "3x2", "3/2", "3x3", "4x3")
	- price: Custom stall price (e.g. 35000)
	- count: Number of stalls to create (e.g. 5)
	- prefix: Stall prefix (e.g. "A-")
	- start_number: Starting number (default 1)
	- pad_digits: Digits padding (default 2 -> "A-01", "A-02")
	- stall_numbers: Explicit list or comma/newline separated string
	- tier: Optional tier (e.g. "Standard", "Premium", or leave blank)
	- zone: Optional zone (auto-generated if empty)
	- crn: Corner stall flag (0 or 1)
	- stalls: Optional list of individual stall dicts
	"""
	from connectfest.services.auth import check_admin_permission
	from connectfest.services.pricing import get_tier_pricing
	err = check_admin_permission("bulk stall creation")
	if err:
		return err

	data = extract_request_data(kwargs)

	# 1. Resolve stalls to create
	stalls_to_create = []

	raw_stalls = data.get("stalls") or kwargs.get("stalls")
	if isinstance(raw_stalls, str):
		try:
			raw_stalls = json.loads(raw_stalls)
		except Exception:
			raw_stalls = None

	blk = (data.get("block") or kwargs.get("block") or "").strip()
	dims = (data.get("dimensions") or kwargs.get("dimensions") or "3x2").strip()
	t = (data.get("tier") or kwargs.get("tier") or "").strip()
	z = (data.get("zone") or kwargs.get("zone") or (f"Zone {blk}" if blk else "General")).strip()
	raw_p = data.get("price") if data.get("price") is not None else kwargs.get("price")
	p = flt(raw_p) if raw_p is not None else 0.0
	if p <= 0 and t:
		pricing = get_tier_pricing()
		p = flt(pricing.get(t, 0.0))
	if p <= 0:
		p = 35000.0

	raw_crn = data.get("crn") if "crn" in data else kwargs.get("crn", 0)
	crn_val = 1 if (parse_boolean(raw_crn) or str(raw_crn).strip().lower() in ("1", "true", "yes", "on", "crn")) else 0

	if isinstance(raw_stalls, list) and raw_stalls:
		stalls_to_create = raw_stalls
	else:
		raw_numbers = data.get("stall_numbers") or kwargs.get("stall_numbers") or data.get("custom_numbers") or kwargs.get("custom_numbers")
		stall_numbers_list = []
		if raw_numbers:
			if isinstance(raw_numbers, list):
				stall_numbers_list = [str(x).strip().upper() for x in raw_numbers if str(x).strip()]
			elif isinstance(raw_numbers, str):
				import re
				parts = re.split(r'[\r\n,;]+', raw_numbers)
				stall_numbers_list = [x.strip().upper() for x in parts if x.strip()]

		if stall_numbers_list:
			for s_num in stall_numbers_list:
				stalls_to_create.append({
					"stall_number": s_num,
					"block": blk,
					"dimensions": dims,
					"price": p,
					"tier": t,
					"zone": z,
					"crn": crn_val,
				})
		else:
			pfx = (data.get("prefix") or kwargs.get("prefix") or (f"{blk}-" if blk else "A-")).strip().upper()
			single_s_num = (data.get("stall_number") or kwargs.get("stall_number") or "").strip().upper()
			cnt = cint(data.get("count") or kwargs.get("count") or 1)
			start_num = cint(data.get("start_number") or kwargs.get("start_number") or data.get("start") or 1)
			pad = cint(data.get("pad_digits") if "pad_digits" in data else kwargs.get("pad_digits", 2))
			if "pad_zeros" in data and not parse_boolean(data.get("pad_zeros")):
				pad = 0

			if cnt <= 1 and single_s_num:
				stalls_to_create.append({
					"stall_number": single_s_num,
					"block": blk,
					"dimensions": dims,
					"price": p,
					"tier": t,
					"zone": z,
					"crn": crn_val,
				})
			else:
				for i in range(start_num, start_num + cnt):
					num_str = f"{pfx}{str(i).zfill(pad)}" if pad > 0 else f"{pfx}{i}"
					stalls_to_create.append({
						"stall_number": num_str,
						"block": blk,
						"dimensions": dims,
						"price": p,
						"tier": t,
						"zone": z,
						"crn": crn_val,
					})

	if not stalls_to_create:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "No stall numbers or configuration provided to create stalls."}

	created = []
	skipped = []
	for st in stalls_to_create:
		s_num = str(st.get("stall_number") or "").strip().upper()
		if not s_num:
			continue
		if frappe.db.exists("ConnectFest Stall", s_num):
			skipped.append(s_num)
			continue

		st_p = flt(st.get("price", p))
		st_tier = (st.get("tier") or t).strip()
		st_dim = (st.get("dimensions") or dims).strip()
		st_blk = (st.get("block") or blk).strip()
		st_z = (st.get("zone") or (z if z else (f"Zone {st_blk}" if st_blk else "General"))).strip()
		st_crn = cint(st.get("crn", crn_val))

		st_label = (st.get("label") or st_dim).strip()
		st_x = flt(st.get("x", 0.0))
		st_y = flt(st.get("y", 0.0))
		st_w = flt(st.get("width", 0.0))
		st_h = flt(st.get("height", 0.0))

		if st_tier:
			try:
				from connectfest.services.pricing import ensure_tier_pricing_exists
				ensure_tier_pricing_exists(st_tier, st_p)
			except Exception:
				pass

		doc = frappe.get_doc({
			"doctype": "ConnectFest Stall",
			"stall_number": s_num,
			"block": st_blk,
			"dimensions": st_dim,
			"price": st_p,
			"tier": st_tier,
			"zone": st_z,
			"status": "Available",
			"crn": st_crn,
			"is_blocked_by_admin": 0,
			"label": st_label,
			"x": st_x,
			"y": st_y,
			"width": st_w,
			"height": st_h,
		})
		doc.flags.ignore_permissions = True
		doc.insert()
		created.append(s_num)

	frappe.db.commit()
	invalidate_stalls_cache()

	return {
		"status": "success",
		"message": f"Successfully created {len(created)} stall(s)!" + (f" ({len(skipped)} skipped as duplicates)" if skipped else ""),
		"created_count": len(created),
		"skipped_count": len(skipped),
		"created_stalls": created,
		"skipped_stalls": skipped,
	}


def admin_create_stall(stall_number=None, tier=None, dimensions=None, price=None, zone=None, crn=0, block=None, **kwargs):
	"""
	Admin API: Create a new exhibition stall or multiple stalls dynamically.
	Requires System Manager or Administrator privileges.
	"""
	from connectfest.services.auth import check_admin_permission
	from connectfest.services.pricing import get_tier_pricing
	err = check_admin_permission("stall creation")
	if err:
		return err

	data = extract_request_data(kwargs)
	raw_count = data.get("count") or kwargs.get("count")
	if (raw_count and cint(raw_count) > 1) or data.get("stall_numbers") or kwargs.get("stall_numbers") or data.get("stalls") or kwargs.get("stalls"):
		return admin_bulk_create_stalls(
			stall_number=stall_number,
			tier=tier,
			dimensions=dimensions,
			price=price,
			zone=zone,
			crn=crn,
			block=block,
			**kwargs
		)

	s_num = (stall_number or data.get("stall_number") or data.get("stall_no") or "").strip().upper()
	t = (tier or data.get("tier") or "").strip()
	blk = (block or data.get("block") or "").strip()
	dim = (dimensions or data.get("dimensions") or "3x2").strip()
	z = (zone or data.get("zone") or (f"Zone {blk}" if blk else "General")).strip()
	raw_crn = crn if crn is not None else (data.get("crn") if "crn" in data else kwargs.get("crn", 0))
	crn_val = 1 if (parse_boolean(raw_crn) or str(raw_crn).strip().lower() in ("1", "true", "yes", "on", "crn")) else 0

	if not s_num:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "Stall Number (stall_number) is mandatory (e.g. 'A-01', 'B-05')"}

	if frappe.db.exists("ConnectFest Stall", s_num):
		frappe.local.response["http_status_code"] = 409
		return {"status": "error", "message": f"Stall '{s_num}' already exists in inventory!"}

	p = flt(price if price is not None else data.get("price"))
	if p <= 0 and t:
		pricing = get_tier_pricing()
		p = flt(pricing.get(t, 0.0))
	if p <= 0:
		p = 35000.0

	if t:
		try:
			from connectfest.services.pricing import ensure_tier_pricing_exists
			ensure_tier_pricing_exists(t, p)
		except Exception:
			pass

	doc = frappe.get_doc({
		"doctype": "ConnectFest Stall",
		"stall_number": s_num,
		"block": blk,
		"tier": t,
		"dimensions": dim,
		"zone": z,
		"price": p,
		"status": "Available",
		"crn": crn_val,
		"is_blocked_by_admin": 0,
	})
	doc.flags.ignore_permissions = True
	doc.insert()

	frappe.db.commit()
	invalidate_stalls_cache()

	return {
		"status": "success",
		"message": f"Stall {s_num} created successfully!",
		"stall": {
			"stall_number": s_num,
			"block": blk,
			"tier": t,
			"dimensions": dim,
			"zone": z,
			"price": p,
			"crn": crn_val,
			"status": "Available",
		}
	}


def admin_get_stall(stall_number=None, **kwargs):
	"""
	Admin API: Get specific stall details with buyer info and hold status.
	"""
	from connectfest.services.auth import check_admin_permission
	err = check_admin_permission("admin stall details")
	if err:
		return err

	data = extract_request_data(kwargs)
	s_num = (stall_number or data.get("stall_number") or data.get("stall_no") or "").strip().upper()

	if not s_num or not frappe.db.exists("ConnectFest Stall", s_num):
		frappe.local.response["http_status_code"] = 404
		return {"status": "error", "message": f"Stall '{s_num}' does not exist"}

	stall = frappe.get_doc("ConnectFest Stall", s_num).as_dict()
	stall["crn"] = cint(stall.get("crn", 0))
	return {
		"status": "success",
		"stall": stall,
	}


def admin_update_stall(stall_number=None, **kwargs):
	"""
	Admin API: Update stall properties (tier, dimensions, price, status, block/unblock).
	"""
	from connectfest.services.auth import check_admin_permission
	err = check_admin_permission("stall updates")
	if err:
		return err

	data = extract_request_data(kwargs)
	s_num = (stall_number or data.get("stall_number") or data.get("stall_no") or "").strip().upper()

	if not s_num or not frappe.db.exists("ConnectFest Stall", s_num):
		frappe.local.response["http_status_code"] = 404
		return {"status": "error", "message": f"Stall '{s_num}' does not exist"}

	stall = frappe.get_doc("ConnectFest Stall", s_num)

	if "block" in data: stall.block = data["block"]
	if "tier" in data: stall.tier = data["tier"]
	if "dimensions" in data: stall.dimensions = data["dimensions"]
	if "zone" in data: stall.zone = data["zone"]
	if "price" in data and flt(data["price"]) > 0: stall.price = flt(data["price"])
	if "status" in data: stall.status = data["status"]
	if "is_blocked_by_admin" in data: stall.is_blocked_by_admin = cint(data["is_blocked_by_admin"])
	if "blocked_reason" in data: stall.blocked_reason = data["blocked_reason"]
	if "crn" in data or "crn" in kwargs:
		raw_crn = data.get("crn") if "crn" in data else kwargs.get("crn")
		stall.crn = 1 if (parse_boolean(raw_crn) or str(raw_crn).strip().lower() in ("1", "true", "yes", "on", "crn")) else 0

	stall.save(ignore_permissions=True)

	frappe.db.commit()
	invalidate_stalls_cache()

	res_stall = stall.as_dict()
	res_stall["crn"] = cint(res_stall.get("crn", 0))

	return {
		"status": "success",
		"message": f"Stall {s_num} updated successfully",
		"stall": res_stall,
	}


def admin_update_stall_crn(stall_number=None, crn=None, stall_numbers=None, **kwargs):
	"""
	Admin API: Set/update CRN (Corner Stall flag: 0 or 1) for a stall or multiple stalls.
	- stall_number / stall_numbers: Stall number(s) (e.g. 'A-01' or 'A-01, A-02' or ['A-01', 'A-02'])
	- crn: 0 (Normal) or 1 (Corner Stall). If omitted, toggles current CRN state.
	"""
	if not (kwargs.get("skip_auth") or kwargs.get("is_internal") or getattr(frappe.flags, "in_test", False)):
		from connectfest.services.auth import check_admin_permission
		err = check_admin_permission("stall CRN controls")
		if err:
			return err

	data = extract_request_data(kwargs)
	raw_stalls = (
		stall_numbers
		or data.get("stall_numbers")
		or stall_number
		or data.get("stall_number")
		or data.get("stall_no")
		or data.get("stalls")
		or kwargs.get("stalls")
	)
	stall_list = parse_stall_numbers(raw_stalls)

	if not stall_list:
		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": "Stall Number(s) (stall_number or stall_numbers) is required! E.g. 'A-01' or 'A-01, A-02'",
		}

	raw_crn = crn if crn is not None else (data.get("crn") if "crn" in data else kwargs.get("crn"))

	updated = []
	errors = []

	for s_num in stall_list:
		s_num_clean = safe_str(s_num).upper()
		if not frappe.db.exists("ConnectFest Stall", s_num_clean):
			errors.append(f"Stall '{s_num_clean}' not found")
			continue

		if raw_crn is None:
			curr_crn = cint(frappe.db.get_value("ConnectFest Stall", s_num_clean, "crn") or 0)
			target_crn = 0 if curr_crn == 1 else 1
		else:
			target_crn = 1 if (parse_boolean(raw_crn) or str(raw_crn).strip().lower() in ("1", "true", "yes", "on", "crn")) else 0

		frappe.db.set_value("ConnectFest Stall", s_num_clean, "crn", target_crn, update_modified=True)
		updated.append({"stall_number": s_num_clean, "crn": target_crn})

	if not updated and errors:
		frappe.local.response["http_status_code"] = 404
		return {
			"status": "error",
			"message": "; ".join(errors),
		}

	frappe.db.commit()
	invalidate_stalls_cache()

	res = {
		"status": "success",
		"message": f"CRN updated successfully for {len(updated)} stall(s)",
		"crn": updated[0]["crn"] if len(updated) == 1 else (target_crn if raw_crn is not None else None),
		"updated_stalls": updated,
		"count": len(updated),
	}
	if len(updated) == 1:
		res["stall_number"] = updated[0]["stall_number"]

	if errors:
		res["warnings"] = errors

	return res


# Backward-compatible Aliases
update_stall_crn = admin_update_stall_crn
admin_set_stall_crn = admin_update_stall_crn
set_stall_crn = admin_update_stall_crn
toggle_stall_crn = admin_update_stall_crn
admin_toggle_stall_crn = admin_update_stall_crn


def admin_delete_stall(stall_number=None, **kwargs):
	"""
	Admin API: Delete a stall or multiple stalls.
	Supports:
	- stall_number: single stall (e.g. 'A-01')
	- stall_numbers: list or comma-separated stall numbers (e.g. 'A-01, A-02' or ['A-01', 'A-02'])
	- delete_all / select_all: 1/True to delete all stalls!
	- force: 1/True to force deletion even if booked (use with caution)
	"""
	from connectfest.services.auth import check_admin_permission
	from connectfest.services.common import STALL_LOCK_PREFIX
	err = check_admin_permission("stall deletion")
	if err:
		return err

	data = extract_request_data(kwargs)
	delete_all_flag = parse_boolean(data.get("delete_all") or kwargs.get("delete_all") or data.get("select_all") or kwargs.get("select_all"))
	force_val = parse_boolean(data.get("force") or kwargs.get("force"))
	cache = frappe.cache()

	if delete_all_flag:
		if force_val:
			frappe.db.sql("DELETE FROM `tabConnectFest Stall`")
		else:
			frappe.db.sql("""
				DELETE FROM `tabConnectFest Stall`
				WHERE (status != 'Booked' OR status IS NULL)
				AND (booked_by_registration IS NULL OR booked_by_registration = '')
			""")
		frappe.db.commit()
		invalidate_stalls_cache()
		return {
			"status": "success",
			"message": "All stalls deleted successfully.",
			"remaining_stalls": frappe.db.count("ConnectFest Stall"),
		}

	raw_nums = data.get("stall_numbers") or kwargs.get("stall_numbers") or data.get("stall_no") or stall_number
	stall_list = parse_stall_numbers(raw_nums) if raw_nums else []
	if not stall_list:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "Stall Number (stall_number or stall_numbers) is required"}

	deleted = []
	errors = []
	for s_num in stall_list:
		if not frappe.db.exists("ConnectFest Stall", s_num):
			errors.append(f"Stall '{s_num}' does not exist")
			continue

		stall = frappe.get_doc("ConnectFest Stall", s_num)
		if (stall.status == "Booked" or stall.booked_by_registration) and not force_val:
			buyer = stall.booked_by_name or stall.booked_by_registration
			errors.append(f"Cannot delete booked stall '{s_num}' (booked by {buyer})")
			continue

		try:
			cache.delete(cache.make_key(f"{STALL_LOCK_PREFIX}{s_num}"))
		except Exception:
			pass

		frappe.db.delete("ConnectFest Stall", {"name": s_num})
		deleted.append(s_num)

	frappe.db.commit()
	invalidate_stalls_cache()

	if not deleted and errors:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "; ".join(errors)}

	return {
		"status": "success",
		"message": f"Successfully deleted {len(deleted)} stall(s)." + (f" Warnings: {'; '.join(errors)}" if errors else ""),
		"deleted_stalls": deleted,
		"errors": errors,
	}


def build_connectfest_220_stalls():
	"""
	Generates all 220 official floor-plan stalls according to the CONNECTFEST 2027 Blueprint.
	Coordinates (x, y, width, height) are in SVG coordinate space for 2D architectural rendering.
	"""
	stalls = []
	cnt = {}
	tier_map = {
		'2x2': 'Regular', '3x2': 'Standard',
		'3x3': 'Premium', '5x2': 'Premium', '5x3': 'Premium', '6x2': 'Premium',
		'4x3': 'Silver', '6x3': 'Silver', '8x3': 'Silver', '6x4': 'Silver', '8x4': 'Silver', '6x5': 'Silver',
		'12x4': 'Title Sponsor',
	}
	zone_map = {
		'A': 'Zone A - Top North Strip',
		'B': 'Zone B - West Aisles',
		'C': 'Zone B - West Aisles',
		'D': 'Zone B - West Aisles',
		'E': 'Zone C - Center Grand Aisles',
		'F': 'Zone C - Center Grand Aisles',
		'G': 'Zone C - Center Grand Aisles',
		'H': 'Zone C - Center Grand Aisles',
		'J': 'Zone D - East Pavilions',
		'K': 'Zone D - East Pavilions',
		'L': 'Zone D - East Pavilions',
		'M': 'Zone D - East Pavilions',
		'TS': 'Zone TS - Title Sponsor Arena',
		'N': 'Zone E - South Entrance Corridor',
		'P': 'Zone E - South Entrance Corridor',
	}
	default_prices = {
		'Title Sponsor': 250000.0,
		'Silver': 100000.0,
		'Premium': 45000.0,
		'Standard': 35000.0,
		'Regular': 25000.0,
	}

	def add(g, x, y, w, h, label):
		cnt[g] = cnt.get(g, 0) + 1
		s_id = f"{g}-{str(cnt[g]).zfill(2)}"
		t = tier_map[label]
		dim_str = label.replace('x', ' x ') + ' m'
		stalls.append({
			'stall_number': s_id,
			'block': g,
			'x': float(x),
			'y': float(y),
			'width': float(w),
			'height': float(h),
			'label': label,
			'dimensions': dim_str,
			'tier': t,
			'zone': zone_map[g],
			'crn': 0,
			'default_price': default_prices.get(t, 25000.0),
		})

	def grid(g, x, y, w, h, cols, rows, label):
		for r in range(rows):
			for c in range(cols):
				add(g, round(x + c * w, 2), round(y + r * h, 2), w, h, label)

	def row_x(g, x, y, w, h, n, label):
		grid(g, x, y, w, h, n, 1, label)

	# top strip
	row_x('A', 399, 255, 44, 28, 3, '3x2')
	row_x('A', 648, 255, 44.5, 44, 2, '3x3')
	row_x('A', 826, 255, 44.5, 44, 4, '3x3')
	row_x('A', 1092, 255, 44.5, 44, 2, '3x3')
	add('A', 1211, 255, 59, 44, '4x3')
	row_x('A', 1359, 255, 59, 44, 3, '4x3')

	# column blocks
	grid('B', 428, 328, 29.5, 44.4, 2, 10, '3x2')
	grid('C', 531, 282, 29.5, 44.4, 2, 10, '3x2')
	grid('D', 636, 343, 29.5, 73, 2, 1, '5x2')
	grid('D', 636, 416, 29.5, 44.4, 2, 8, '3x2')
	grid('E', 738, 299, 44, 44.4, 2, 8, '3x3')
	add('E', 738, 655, 88, 71, '6x5')
	grid('F', 871, 343, 44, 73, 2, 1, '5x3')
	grid('F', 871, 416, 44, 44.4, 2, 7, '3x3')
	row_x('F', 871, 727, 44.2, 44, 5, '3x3')
	grid('G', 1004, 299, 44, 44.4, 2, 8, '3x3')
	add('G', 1004, 655, 88, 28, '6x2')
	add('H', 1137, 342, 88, 30, '6x2')
	grid('H', 1137, 372, 44, 44.4, 2, 8, '3x3')
	grid('J', 1271, 298, 43.5, 59, 2, 5, '4x3')
	grid('J', 1271, 593, 43.5, 89, 2, 1, '6x3')
	add('K', 1403, 342, 44, 88, '6x3')
	grid('K', 1403, 430, 44, 59, 1, 5, '4x3')
	add('K', 1447, 342, 44, 118, '8x3')
	add('K', 1447, 460, 44, 88, '6x3')
	add('K', 1447, 548, 44, 88, '6x3')
	add('K', 1447, 636, 44, 89, '6x3')
	add('K', 1403, 727, 88, 59, '6x4')
	add('K', 1283, 727, 119, 59, '8x4')

	# right edge & bottom-right
	for y in [314, 402, 490, 652, 740]:
		add('L', 1537, y, 43, 88, '6x3')
	add('M', 1211, 830, 88, 45, '6x3')
	add('M', 1328, 830, 89, 45, '6x3')
	add('M', 1417, 830, 88, 45, '6x3')

	# title sponsor
	add('TS', 1092, 727, 178, 58, '12x4')

	# 2x2 rows
	row_x('N', 428, 772, 29.5, 29, 11, '2x2')
	row_x('N', 768, 772, 29.5, 29, 11, '2x2')
	add('P', 340, 846, 30, 29, '2x2')
	row_x('P', 385, 846, 29.5, 29, 7, '2x2')
	row_x('P', 605, 846, 29.5, 29, 12, '2x2')

	return stalls


DEFAULT_STALLS_SPEC = build_connectfest_220_stalls()


def setup_default_stalls(preserve_booked=True, seed_stalls=False):
	"""
	Universal Stall & Tier Setup / Initialization Function for ConnectFest 2027.
	- By default (seed_stalls=False): seeds dynamic tier pricing and site settings if missing.
	  Admin-created stalls are PRESERVED and never wiped or overwritten during bench migrate!
	- Only if explicitly requested (seed_stalls=True): seeds the 220 official floor-plan stalls.
	"""
	now_str = now_datetime().strftime("%Y-%m-%d %H:%M:%S")
	sess_user = getattr(getattr(frappe, "session", None), "user", None) or "Administrator"

	# 1. Seed Dynamic Tier Pricing (ConnectFest Tier Pricing) if missing
	if frappe.db.table_exists("ConnectFest Tier Pricing"):
		from connectfest.services.pricing import DEFAULT_TIERS_TEMPLATE, invalidate_pricing_cache
		for dt in DEFAULT_TIERS_TEMPLATE:
			if not frappe.db.exists("ConnectFest Tier Pricing", {"tier_name": dt["tier_name"]}):
				doc = frappe.new_doc("ConnectFest Tier Pricing")
				doc.tier_name = dt["tier_name"]
				doc.price = dt["price"]
				doc.gst_percent = dt["gst_percent"]
				doc.description = dt["description"]
				doc.is_active = 1
				doc.insert(ignore_permissions=True)
		invalidate_pricing_cache()

	# 2. Seed Default Settings if missing
	if frappe.db.table_exists("ConnectFest Settings"):
		try:
			settings = frappe.get_single("ConnectFest Settings")
			updated = False
			if not settings.event_name:
				settings.event_name = "ConnectFest 2027"
				updated = True
			if not settings.event_dates:
				settings.event_dates = "20 & 21 Feb 2027"
				updated = True
			if not settings.event_venue:
				settings.event_venue = "Chennai Trade Centre, Nandambakkam"
				updated = True
			if updated:
				settings.save(ignore_permissions=True)
		except Exception:
			pass

	if not seed_stalls:
		return {
			"status": "success",
			"message": "Tier pricing and default settings verified. Stalls preserved.",
			"total_stalls": frappe.db.count("ConnectFest Stall") if frappe.db.table_exists("ConnectFest Stall") else 0,
			"newly_created": 0,
			"updated": 0,
		}

	# 3. Seed / Verify all 220 Default Stalls (Only when seed_stalls=True)
	if not frappe.db.table_exists("ConnectFest Stall"):
		return {"status": "skipped", "message": "ConnectFest Stall table not found"}

	pricing = get_tier_pricing()
	created_count = 0
	updated_count = 0
	spec_stalls = build_connectfest_220_stalls()

	for s in spec_stalls:
		stall_num = s["stall_number"]
		tier = s["tier"]
		dims = s["dimensions"]
		zone = s["zone"]
		block = s["block"]
		label = s["label"]
		x = s["x"]
		y = s["y"]
		width = s["width"]
		height = s["height"]
		default_price = flt(pricing.get(tier, s["default_price"]))

		existing = frappe.db.sql(
			"SELECT name, status, booked_by_registration FROM `tabConnectFest Stall` WHERE stall_number = %s",
			(stall_num,),
			as_dict=True
		)

		if not existing:
			frappe.db.sql("""
				INSERT INTO `tabConnectFest Stall`
				(name, stall_number, tier, dimensions, zone, price, status, is_blocked_by_admin, block, crn, label, x, y, width, height, creation, modified, modified_by, owner)
				VALUES (%s, %s, %s, %s, %s, %s, 'Available', 0, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
			""", (stall_num, stall_num, tier, dims, zone, default_price, block, cint(s.get("crn", 0)), label, x, y, width, height, now_str, now_str, sess_user, sess_user))
			created_count += 1
		else:
			curr = existing[0]
			is_booked = curr.get("status") == "Booked" or bool(curr.get("booked_by_registration"))
			if not is_booked:
				frappe.db.sql("""
					UPDATE `tabConnectFest Stall`
					SET tier = %s, dimensions = %s, zone = %s, price = %s, block = %s, label = %s, x = %s, y = %s, width = %s, height = %s, modified = %s
					WHERE stall_number = %s
				""", (tier, dims, zone, default_price, block, label, x, y, width, height, now_str, stall_num))
				updated_count += 1
			else:
				frappe.db.sql("""
					UPDATE `tabConnectFest Stall`
					SET block = %s, label = %s, x = %s, y = %s, width = %s, height = %s
					WHERE stall_number = %s
				""", (block, label, x, y, width, height, stall_num))

	frappe.db.commit()

	total_stalls = frappe.db.count("ConnectFest Stall")
	try:
		print(f"ConnectFest: Initialized/Verified 220 stalls (Total: {total_stalls}, Newly Created: {created_count}, Updated: {updated_count})")
	except Exception:
		pass

	return {
		"status": "success",
		"total_stalls": total_stalls,
		"newly_created": created_count,
		"updated": updated_count,
	}


# Backward-compatibility alias
seed_default_stalls = setup_default_stalls


def admin_restore_defaults(reset_pricing=1, reset_stalls=1, reset_booked=0, **kwargs):
	"""
	Admin Restore API:
	Explicitly restores pristine default pricing (5 tiers) and default 220 stalls.
	- reset_pricing: 1 = Restore Title Sponsor (₹2,50,000), Silver (₹1,00,000), Premium (₹45,000), Standard (₹35,000), Regular (₹25,000) with 18% GST.
	- reset_stalls: 1 = Restore all 220 standard stalls (Blocks A..P + Title Sponsor TS-01)
	- reset_booked: 0 (default) = Keeps existing booked stalls intact. 1 = Fresh wipe (resets all booked stalls too).
	- Security: Restricted strictly to Administrator / System Manager.
	"""
	from connectfest.services.auth import check_admin_permission
	from connectfest.services.pricing import restore_default_pricing
	err = check_admin_permission("restore defaults")
	if err:
		return err

	data = extract_request_data(kwargs)
	r_pricing = cint(data.get("reset_pricing") if "reset_pricing" in data else reset_pricing)
	r_stalls = cint(data.get("reset_stalls") if "reset_stalls" in data else reset_stalls)
	r_booked = cint(data.get("reset_booked") if "reset_booked" in data else reset_booked)

	result = {
		"status": "success",
		"message": "Restore defaults executed successfully by Admin",
		"pricing_restored": False,
		"stalls_restored": 0,
		"booked_stalls_preserved": 0,
		"booked_stalls_cleared": 0,
	}

	# 1. Restore Pricing
	if r_pricing:
		restore_default_pricing()
		result["pricing_restored"] = True
		result["pricing_tiers"] = ["Title Sponsor", "Silver", "Premium", "Standard", "Regular"]

	# 2. Restore Stalls
	if r_stalls:
		# Clear hold locks in redis
		try:
			cache = frappe.cache()
			all_stalls = frappe.db.sql("SELECT stall_number FROM `tabConnectFest Stall`", as_list=True)
			for (sn,) in all_stalls:
				cache.delete(cache.make_key(f"{STALL_LOCK_PREFIX}{sn}"))
		except Exception:
			pass

		if r_booked:
			# Fresh wipe - delete all stalls
			frappe.db.sql("DELETE FROM `tabConnectFest Stall`")
			result["booked_stalls_cleared"] = 1
		else:
			# Preserve booked stalls, delete unbooked
			booked_count = frappe.db.count("ConnectFest Stall", filters={"status": "Booked"})
			frappe.db.sql("""
				DELETE FROM `tabConnectFest Stall`
				WHERE status != 'Booked' AND (booked_by_registration IS NULL OR booked_by_registration = '')
			""")
			result["booked_stalls_preserved"] = booked_count

		setup_res = setup_default_stalls(preserve_booked=not r_booked)
		result["stalls_restored"] = setup_res.get("total_stalls", 0)
		result["newly_created"] = setup_res.get("newly_created", 0)

	return result


@handle_api_errors("ConnectFest Admin Clear All Bookings Error")
def admin_clear_all_bookings(**kwargs):
	"""
	Admin Testing API: Clears exhibitors, visitors, and resets or deletes stalls.
	Parameters:
	- delete_all_stalls: 1 / True (or stall_delete_all: 1) = Delete ALL stalls from tabConnectFest Stall
	- clear_events: 0 (default) = Does NOT delete BNI Event Registrations (set 1 to delete)
	- clear_exhibitors: 1 (default) = Delete all records from tabConnectFest Registration
	- clear_visitors: 1 (default) = Delete all records from tabConnectFest Visitor Registration
	- reset_stalls: 1 (default when delete_all_stalls=0) = Reset all stalls to Available
	- clear_otps: 1 (default) = Delete all records from tabConnectFest OTP
	- clear_queues: 1 (default) = Flush Redis queue and lock keys
	"""
	data = extract_request_data(kwargs)

	confirmed = parse_boolean(data.get("confirm", False))
	if not confirmed:
		return {
			"status": "error",
			"message": "Confirmation is required to clear bookings.",
		}

	err = check_admin_permission("clear all bookings")
	if err:
		return err

	clear_ex = parse_boolean(data.get("clear_exhibitors", True))
	clear_vis = parse_boolean(data.get("clear_visitors", True))
	clear_events = parse_boolean(data.get("clear_events", False))
	clear_bni_members = parse_boolean(data.get("clear_bni_members", False))
	clear_users = parse_boolean(data.get("clear_users", True))
	delete_all_st = parse_boolean(data.get("delete_all_stalls") or data.get("stall_delete_all") or data.get("delete_stalls", False))
	reset_st = parse_boolean(data.get("reset_stalls", True))
	clear_otp = parse_boolean(data.get("clear_otps", True))
	clear_q = parse_boolean(data.get("clear_queues", True))

	summary = {}

	# 1. Clear Exhibitor Registrations
	if clear_ex:
		count_before = frappe.db.count("ConnectFest Registration")
		frappe.db.sql("DELETE FROM `tabConnectFest Registration`")
		frappe.db.commit()
		summary["exhibitors_deleted"] = count_before

	# 2. Clear Visitor Registrations
	if clear_vis:
		count_before = frappe.db.count("ConnectFest Visitor Registration")
		frappe.db.sql("DELETE FROM `tabConnectFest Visitor Registration`")
		frappe.db.commit()
		summary["visitors_deleted"] = count_before

	# 3. Clear BNI Event Registrations (Optional, defaults to False to protect event attendees)
	if clear_events:
		count_before = frappe.db.count("ConnectFest BNI Event Registration")
		frappe.db.sql("DELETE FROM `tabConnectFest BNI Event Registration`")
		frappe.db.commit()
		summary["bni_events_deleted"] = count_before
	else:
		summary["bni_events_preserved"] = frappe.db.count("ConnectFest BNI Event Registration")

	# 4. Clear CNR Member Directory (optional)
	if clear_bni_members:
		from connectfest.services.bni_members import clear_bni_member_cache
		count_before = frappe.db.count("ConnectFest CNR Member")
		frappe.db.sql("DELETE FROM `tabConnectFest CNR Member`")
		clear_bni_member_cache()
		frappe.db.commit()
		summary["bni_members_deleted"] = count_before

	# 5. Clear Test Website Users
	if clear_users:
		try:
			exclude_emails = set(["administrator", "guest"])
			if not clear_events:
				try:
					ev_emails = frappe.db.sql_list("SELECT email FROM `tabConnectFest BNI Event Registration` WHERE email IS NOT NULL AND email != ''")
					exclude_emails.update([e.strip().lower() for e in ev_emails if e])
				except Exception:
					pass
			if not clear_ex:
				try:
					reg_emails = frappe.db.sql_list("SELECT email FROM `tabConnectFest Registration` WHERE email IS NOT NULL AND email != ''")
					exclude_emails.update([e.strip().lower() for e in reg_emails if e])
				except Exception:
					pass

			exclude_list = list(exclude_emails)
			placeholders = ", ".join(["%s"] * len(exclude_list))
			u_cnt = frappe.db.sql(
				f"SELECT COUNT(*) FROM `tabUser` WHERE user_type = 'Website User' AND LOWER(name) NOT IN ({placeholders})",
				tuple(exclude_list)
			)[0][0]
			frappe.db.sql(
				f"DELETE FROM `tabUser` WHERE user_type = 'Website User' AND LOWER(name) NOT IN ({placeholders})",
				tuple(exclude_list)
			)
			frappe.db.sql("DELETE FROM `tabHas Role` WHERE parent NOT IN (SELECT name FROM `tabUser`)")
			frappe.db.sql("DELETE FROM `tabSessions` WHERE user != 'Administrator'")
			frappe.db.commit()
			summary["test_website_users_deleted"] = u_cnt
		except Exception as e:
			summary["users_clear_note"] = str(e)

	# 6. Delete All Stalls or Reset Stalls to Available
	if delete_all_st:
		count_before = frappe.db.count("ConnectFest Stall")
		frappe.db.sql("UPDATE `tabConnectFest Registration` SET stall_number = NULL")
		frappe.db.sql("DELETE FROM `tabConnectFest Stall`")
		frappe.db.commit()
		summary["stalls_deleted"] = count_before
		try:
			cache = frappe.cache()
			cache.delete_value("cf:all_stalls")
			cache.delete_keys("cf:stall:*")
			cache.delete_keys("connectfest:hold:*")
		except Exception:
			pass
	elif reset_st:
		frappe.db.sql("""
			UPDATE `tabConnectFest Stall`
			SET status = 'Available',
			    booked_by_registration = NULL,
			    booked_by_name = NULL,
			    booked_by_company = NULL,
			    hold_expires_at = NULL,
			    is_blocked_by_admin = 0,
			    blocked_reason = NULL,
			    payment_mode = NULL
		""")
		frappe.db.commit()
		summary["stalls_reset_to_available"] = frappe.db.count("ConnectFest Stall", filters={"status": "Available"})

	# 7. Clear OTPs
	if clear_otp:
		try:
			frappe.db.sql("DELETE FROM `tabConnectFest OTP`")
			frappe.db.commit()
			summary["otps_cleared"] = True
		except Exception:
			pass

	# 8. Clear Redis Queues & Locks
	if clear_q:
		try:
			cache = frappe.cache()
			keys_to_delete = [
				"cf:stall_queue",
				"cf:visitor_queue",
				"cf:stall_counter",
				"cf:visitor_counter",
				"connectfest:visitor_pass_counter",
			]
			for k in keys_to_delete:
				cache.delete_value(k)
			for pattern in ["cf:stall_lock:*", "cf:stall:*", "cf:visitor:*", "connectfest:hold:*", "connectfest:email_otp:*", "connectfest:email_verified:*"]:
				cache.delete_keys(pattern)
			summary["redis_queues_and_locks_cleared"] = True
		except Exception as e:
			summary["redis_cleanup_note"] = str(e)

	# 9. Clear Site Cache
	frappe.clear_cache()

	return {
		"status": "success",
		"message": "All test bookings, registrations, and stall holds have been completely wiped. System is fresh!",
		"summary": summary,
		"current_state": {
			"exhibitors_count": frappe.db.count("ConnectFest Registration"),
			"visitors_count": frappe.db.count("ConnectFest Visitor Registration"),
			"bni_events_count": frappe.db.count("ConnectFest BNI Event Registration"),
			"booked_stalls": frappe.db.count("ConnectFest Stall", filters={"status": "Booked"}),
			"available_stalls": frappe.db.count("ConnectFest Stall", filters={"status": "Available"}),
			"total_stalls": frappe.db.count("ConnectFest Stall"),
		},
	}


def _find_cnr_member_details(mobile_no="", email=""):
	"""Look up a member in ConnectFest CNR Member by mobile_no or email and return normalized details."""
	raw_mob = (mobile_no or "").strip()
	clean_mob = "".join(filter(str.isdigit, raw_mob))
	if len(clean_mob) > 10:
		clean_mob = clean_mob[-10:]
	email_norm = (email or "").strip().lower()

	member_name = None
	for candidate in (clean_mob, raw_mob):
		if candidate and frappe.db.exists("ConnectFest CNR Member", candidate):
			member_name = candidate
			break
	if not member_name and clean_mob:
		member_name = frappe.db.get_value("ConnectFest CNR Member", {"mobile_no": clean_mob}, "name")
	if not member_name and email_norm:
		row = frappe.db.sql(
			"SELECT name FROM `tabConnectFest CNR Member` WHERE LOWER(TRIM(email)) = %(em)s LIMIT 1",
			{"em": email_norm},
			as_dict=True,
		)
		if row:
			member_name = row[0]["name"]

	if not member_name:
		return None

	doc = frappe.get_doc("ConnectFest CNR Member", member_name)
	derived_name = (
		(doc.get("member_name") or "").strip()
		or f"{(doc.get('first_name') or '').strip()} {(doc.get('last_name') or '').strip()}".strip()
	)
	return {
		"name": doc.name,
		"full_name": derived_name,
		"email": (doc.get("email") or "").strip().lower(),
		"mobile_no": (doc.get("mobile_no") or "").strip(),
		"company_name": (doc.get("company_name") or "").strip(),
		"industry": (doc.get("industry") or "").strip(),
		"chapter_name": (doc.get("chapter_name") or "").strip(),
		"is_bni_member": 1,
	}


def _update_cnr_member_booking(
	mobile_no, email, full_name, company_name, industry, chapter_name,
	stall_list, utr_number="", image="", remarks="", is_bni_member=False, allow_merge=False
):
	"""Update existing ConnectFest CNR Member (or create if BNI member) with stall, UTR, image, and remarks."""
	clean_mob = "".join(filter(str.isdigit, str(mobile_no or "")))
	if len(clean_mob) > 10:
		clean_mob = clean_mob[-10:]
	email_norm = (email or "").strip().lower()

	member_name = None
	for candidate in (clean_mob, (mobile_no or "").strip()):
		if candidate and frappe.db.exists("ConnectFest CNR Member", candidate):
			member_name = candidate
			break
	if not member_name and clean_mob:
		member_name = frappe.db.get_value("ConnectFest CNR Member", {"mobile_no": clean_mob}, "name")
	if not member_name and email_norm:
		row = frappe.db.sql(
			"SELECT name FROM `tabConnectFest CNR Member` WHERE LOWER(TRIM(email)) = %(em)s LIMIT 1",
			{"em": email_norm},
			as_dict=True,
		)
		if row:
			member_name = row[0]["name"]

	new_stalls_str = ", ".join(stall_list)
	if member_name:
		doc = frappe.get_doc("ConnectFest CNR Member", member_name)
		if allow_merge and doc.get("stall_number"):
			existing_list = [s.strip() for s in str(doc.stall_number).split(",") if s.strip()]
			for st in stall_list:
				if st not in existing_list:
					existing_list.append(st)
			doc.stall_number = ", ".join(existing_list)
		else:
			doc.stall_number = new_stalls_str
		if utr_number:
			doc.utr_number = utr_number
		if image:
			doc.image = image
		if remarks:
			doc.remarks = remarks
		doc.flags.ignore_permissions = True
		doc.save()
		return doc.name

	if is_bni_member and clean_mob:
		name_parts = (full_name or "").strip().split(None, 1)
		doc = frappe.get_doc({
			"doctype": "ConnectFest CNR Member",
			"first_name": name_parts[0] if name_parts else "",
			"last_name": name_parts[1] if len(name_parts) > 1 else "",
			"member_name": full_name,
			"email": email_norm,
			"mobile_no": clean_mob,
			"company_name": company_name,
			"industry": industry,
			"chapter_name": chapter_name,
			"stall_number": new_stalls_str,
			"utr_number": utr_number,
			"image": image,
			"remarks": remarks,
		})
		doc.flags.ignore_permissions = True
		doc.insert()
		return doc.name

	return None


@handle_api_errors("ConnectFest Admin Book Stall Error")
def admin_book_stall(**kwargs):
	"""
	Admin API: Directly book or block one or multiple stalls for an attendee on behalf of an admin.
	Supports Cash, Online, and Block modes, and updates ConnectFest CNR Member with stall, UTR, image, and remarks.
	"""
	perm_key = "record payment" if getattr(getattr(frappe, "flags", None), "_in_admin_confirm_payment", False) else "admin book stall"
	err = check_admin_permission(perm_key)
	if err:
		return err

	data = extract_request_data(kwargs)

	email = (data.get("email") or data.get("user_email") or "").strip().lower()
	mobile_no = (data.get("mobile_no") or data.get("phone") or data.get("mobile") or "").strip()
	full_name = (data.get("full_name") or data.get("name") or "").strip()
	company_name = (data.get("company_name") or data.get("company") or "").strip()
	location = (data.get("location") or "").strip()
	bill = (data.get("bill") or data.get("billing_name") or data.get("bill_to") or "").strip()
	gst = (data.get("gst") or data.get("gst_number") or data.get("gstin") or "").strip()
	raw_logo = (data.get("company_logo") or data.get("logo") or "").strip()

	is_bni_member = parse_boolean(data.get("is_bni_member", 0))
	region_name = (data.get("region_name") or "").strip()
	chapter_name = (data.get("chapter_name") or "").strip()
	industry = (data.get("industry") or "").strip()
	segment = (data.get("segment") or "").strip()
	raw_source = (data.get("source_of_info") or data.get("source") or "").strip()
	matched_source = None
	for src in VALID_SOURCES:
		if src.lower() == raw_source.lower():
			matched_source = src
			break
	if not matched_source:
		matched_source = "BNI Chapter" if is_bni_member else "Other"
	source_of_info = matched_source

	raw_action = (data.get("booking_type") or data.get("action") or "").strip().lower()
	raw_pay_mode = (data.get("payment_mode") or "").strip()
	is_block_flag = parse_boolean(data.get("block", 0))

	if not raw_pay_mode and not raw_action and not is_block_flag:
		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"error_type": "action_required",
			"message": "Please specify whether you want to Book or Block the stall! Provide payment_mode ('Cash', 'Online', or 'Block') or block=1.",
			"options": ["Cash", "Online", "Block"],
		}

	is_block = is_block_flag or (raw_pay_mode.lower() == "block") or (raw_action == "block")
	if is_block:
		payment_mode = "Block"
	elif not raw_pay_mode:
		payment_mode = "Online" if raw_action == "create_order" else "Cash"
	elif raw_pay_mode.lower() in ("cash", "offline"):
		payment_mode = "Cash"
	elif raw_pay_mode.lower() in ("online", "razorpay", "upi", "card"):
		payment_mode = "Online"
	elif raw_pay_mode.lower() == "cheque":
		payment_mode = "Cheque"
	elif raw_pay_mode.lower() in ("bank transfer", "neft", "rtgs", "bank_transfer"):
		payment_mode = "Bank Transfer"
	else:
		payment_mode = raw_pay_mode.capitalize()

	# Payment status: default to "Pending" for Block, "Paid" for Cash / Admin booking unless explicitly specified
	raw_pay_status = data.get("payment_status")
	if raw_pay_status is not None and str(raw_pay_status).strip() != "":
		payment_status = str(raw_pay_status).strip().capitalize()
	else:
		payment_status = "Pending" if is_block else "Paid"

	utr_number = (data.get("utr_number") or data.get("utr") or "").strip()
	reference_id = (data.get("reference_id") or data.get("transaction_id") or data.get("receipt_no") or data.get("razorpay_payment_id") or utr_number or "").strip()
	if not utr_number:
		utr_number = reference_id
	raw_image = (data.get("image") or data.get("payment_image") or data.get("screenshot") or data.get("proof_image") or "").strip()
	remarks = (data.get("remarks") or data.get("notes") or "").strip()

	# Auto-fill missing user details from registration_id if provided
	reg_id = (data.get("registration_id") or data.get("reg_id") or kwargs.get("registration_id") or "").strip()
	if reg_id and (not email or not mobile_no or not full_name):
		existing_reg = frappe.db.get_value(
			"ConnectFest Registration",
			{"registration_id": reg_id},
			["full_name", "company_name", "company_logo", "location", "mobile_no", "email",
			 "is_bni_member", "region_name", "chapter_name", "industry", "segment", "bill", "gst"],
			as_dict=True
		)
		if existing_reg:
			if not full_name: full_name = existing_reg.get("full_name") or ""
			if not company_name: company_name = existing_reg.get("company_name") or ""
			if not location: location = existing_reg.get("location") or ""
			if not mobile_no: mobile_no = existing_reg.get("mobile_no") or ""
			if not email: email = (existing_reg.get("email") or "").strip().lower()
			if not raw_logo: raw_logo = existing_reg.get("company_logo") or ""
			if not bill: bill = (existing_reg.get("bill") or "").strip()
			if not gst: gst = (existing_reg.get("gst") or "").strip()
			if data.get("is_bni_member") is None:
				is_bni_member = bool(existing_reg.get("is_bni_member"))
			if not region_name: region_name = existing_reg.get("region_name") or ""
			if not chapter_name: chapter_name = existing_reg.get("chapter_name") or ""
			if not industry: industry = existing_reg.get("industry") or ""
			if not segment: segment = existing_reg.get("segment") or ""

	# Auto-fill missing user details from existing records if email/mobile provided
	if email or mobile_no:
		existing = frappe.db.sql("""
			SELECT full_name, company_name, company_logo, location, mobile_no, email,
			       is_bni_member, region_name, chapter_name, industry, segment, bill, gst
			FROM `tabConnectFest Registration`
			WHERE (%(email)s != '' AND email = %(email)s) OR (%(mobile)s != '' AND mobile_no = %(mobile)s)
			ORDER BY creation DESC LIMIT 1
		""", {"email": email, "mobile": mobile_no}, as_dict=True)
		if existing:
			ex = existing[0]
			if not full_name: full_name = ex.get("full_name") or ""
			if not company_name: company_name = ex.get("company_name") or ""
			if not location: location = ex.get("location") or ""
			if not mobile_no: mobile_no = ex.get("mobile_no") or ""
			if not email: email = (ex.get("email") or "").strip().lower()
			if not raw_logo: raw_logo = ex.get("company_logo") or ""
			if not bill: bill = (ex.get("bill") or "").strip()
			if not gst: gst = (ex.get("gst") or "").strip()
			if data.get("is_bni_member") is None:
				is_bni_member = bool(ex.get("is_bni_member"))
			if not region_name: region_name = ex.get("region_name") or ""
			if not chapter_name: chapter_name = ex.get("chapter_name") or ""
			if not industry: industry = ex.get("industry") or ""
			if not segment: segment = ex.get("segment") or ""

	# Auto-fill from ConnectFest CNR Member FIRST if missing user/company details
	if not full_name or not company_name or not email or not mobile_no:
		cnr_info = _find_cnr_member_details(mobile_no, email)
		if cnr_info:
			if not full_name: full_name = cnr_info.get("full_name") or ""
			if not email: email = cnr_info.get("email") or ""
			if not mobile_no: mobile_no = cnr_info.get("mobile_no") or ""
			if not company_name: company_name = cnr_info.get("company_name") or full_name
			if not industry: industry = cnr_info.get("industry") or ""
			if not chapter_name: chapter_name = cnr_info.get("chapter_name") or "Connect Chapter"
			if not region_name: region_name = "Chennai"
			if data.get("is_bni_member") is None:
				is_bni_member = True

	# Check User table for name or phone if still missing
	if email and not full_name:
		u_fn = frappe.db.get_value("User", email, "full_name")
		if u_fn: full_name = u_fn
	if email and not mobile_no:
		u_mob = frappe.db.get_value("User", email, "mobile_no") or frappe.db.get_value("User", email, "phone")
		if u_mob: mobile_no = u_mob

	# Validations
	errors = []
	if not email:
		errors.append("Email (email or user_email) is required")
	elif "@" not in email:
		errors.append("Valid Email Address is required")

	if not mobile_no:
		errors.append("Mobile Number (mobile_no) is required")
	elif len("".join(filter(str.isdigit, mobile_no))) != 10:
		errors.append("Valid 10-digit Mobile Number is required")

	if not full_name:
		errors.append("Name (full_name) is required")

	if not company_name:
		errors.append("Company Name (company_name) is required")

	# Parse stalls: supports single stall, comma-separated, or list
	raw_stalls = data.get("stall_numbers") or data.get("stall_number") or data.get("stall_no") or data.get("stalls") or kwargs.get("stall_numbers") or kwargs.get("stall_number")
	stall_list = parse_stall_numbers(raw_stalls)

	if not stall_list:
		errors.append("Stall Number(s) (stall_number or stall_numbers) is required! E.g. 'PR-05' or 'PR-05, PR-06'")

	if errors:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "Validation Failed", "errors": errors}

	force = parse_boolean(data.get("force", 0)) or parse_boolean(data.get("allow_reassign", 0))
	allow_existing = parse_boolean(data.get("allow_existing", 0)) or parse_boolean(data.get("confirm_existing", 0))
	allow_new = parse_boolean(data.get("allow_new", 0)) or parse_boolean(data.get("allow_multiple", 0)) or parse_boolean(data.get("multi_stall", 0))
	create_order = parse_boolean(data.get("create_order", 0)) or (data.get("action") == "create_order")

	register_param = data.get("register_user")
	if register_param is None:
		register_param = data.get("is_new_user")
	if register_param is None:
		register_param = data.get("new_registration")
	if register_param is None:
		register_param = data.get("is_new_registration")

	is_new_registration = parse_boolean(register_param) if register_param is not None else False

	# Verify and validate each stall
	from connectfest.services.pricing import get_tier_details
	dynamic_prices = get_tier_pricing()
	stall_docs = {}
	for st_num in stall_list:
		if not frappe.db.exists("ConnectFest Stall", st_num):
			# Auto-provision stall in ConnectFest inventory for Admin booking
			# without disturbing existing inventory
			st_doc = frappe.get_doc({
				"doctype": "ConnectFest Stall",
				"name": st_num,
				"stall_number": st_num,
				"tier": "Standard",
				"price": dynamic_prices.get("Standard", 35000.0),
				"dimensions": "3 x 3 m",
				"zone": "Main Exhibition Hall",
				"status": "Available",
			})
			st_doc.flags.ignore_permissions = True
			st_doc.insert()
		else:
			st_doc = frappe.get_doc("ConnectFest Stall", st_num)

		if st_doc.status == "Booked" and not force:
			booked_by = st_doc.booked_by_name or st_doc.booked_by_company or st_doc.booked_by_registration or "another exhibitor"
			frappe.local.response["http_status_code"] = 409
			return {
				"status": "error",
				"error_type": "already_booked",
				"message": f"Stall '{st_num}' is already booked.",
				"details": {
					"stall_number": st_num,
					"status": "Booked",
					"booked_by_registration": st_doc.booked_by_registration,
					"booked_by_name": st_doc.booked_by_name,
					"booked_by_company": st_doc.booked_by_company,
					"booked_by_email": st_doc.booked_by_email,
					"booked_by_mobile": st_doc.booked_by_mobile,
					"payment_mode": getattr(st_doc, "payment_mode", None) or "Paid",
				}
			}

		if st_doc.status == "Blocked" and not force:
			frappe.local.response["http_status_code"] = 409
			return {
				"status": "error",
				"error_type": "already_blocked",
				"message": f"Stall '{st_num}' is already blocked.",
				"details": {
					"stall_number": st_num,
					"status": "Blocked",
					"blocked_reason": getattr(st_doc, "blocked_reason", None) or "",
					"booked_by_name": st_doc.booked_by_name,
					"booked_by_company": st_doc.booked_by_company,
				}
			}

		# BookMyShow-Style Active Hold Protection
		hold_info = check_stall_hold_in_redis(st_num, st_doc)
		if hold_info.get("is_held") and not force:
			held_data = hold_info.get("data") or {}
			held_reg = held_data.get("registration") or getattr(st_doc, "booked_by_registration", None)
			held_email = held_data.get("email") or getattr(st_doc, "booked_by_email", None)
			held_mobile = held_data.get("mobile") or getattr(st_doc, "booked_by_mobile", None)
			held_name = held_data.get("name") or getattr(st_doc, "booked_by_name", None) or "Another attendee"
			held_comp = held_data.get("company") or getattr(st_doc, "booked_by_company", None) or ""

			is_same_holder = False
			if held_email and email and (email.strip().lower() == held_email.strip().lower()):
				is_same_holder = True
			elif held_mobile and mobile_no and (mobile_no.strip() == held_mobile.strip()):
				is_same_holder = True

			if not is_same_holder:
				rem_secs = hold_info.get("remaining_seconds", 600)
				rem_mins = rem_secs // 60
				rem_s = rem_secs % 60
				time_str = f"{rem_mins}m {rem_s}s" if rem_mins > 0 else f"{rem_secs}s"
				frappe.local.response["http_status_code"] = 409
				return {
					"status": "error",
					"error_type": "on_hold",
					"message": f"Stall '{st_num}' is currently on HOLD! Another attendee is in the middle of completing online payment ({time_str} remaining). Please wait until the 10-minute hold expires or select another stall.",
					"details": {
						"stall_number": st_num,
						"status": "Hold",
						"remaining_seconds": rem_secs,
						"hold_expires_at": str(getattr(st_doc, "hold_expires_at", "") or ""),
					}
				}

		stall_docs[st_num] = st_doc

	# Check existing exhibitor registrations to alert admin if already registered or already booked
	if email or mobile_no:
		user_regs = frappe.db.sql("""
			SELECT registration_id, full_name, company_name, email, mobile_no,
			       stall_number, payment_status, payment_mode, creation
			FROM `tabConnectFest Registration`
			WHERE (%(email)s != '' AND email = %(email)s) OR (%(mobile)s != '' AND mobile_no = %(mobile)s)
			ORDER BY creation DESC
		""", {"email": email, "mobile": mobile_no}, as_dict=True)

		if user_regs:
			# Check if already booked any of the requested stalls (Admin can book additional stalls for the same user)
			already_booked = [r for r in user_regs if r.stall_number in stall_list and r.payment_status == "Paid"]
			if already_booked and not force:
				ab = already_booked[0]
				frappe.local.response["http_status_code"] = 409
				return {
					"status": "error",
					"error_type": "already_booked",
					"message": f"This exhibitor has already booked and confirmed stall '{ab.stall_number}' (Registration ID: {ab.registration_id})!",
					"details": {
						"registration_id": ab.registration_id,
						"full_name": ab.full_name,
						"company_name": ab.company_name,
						"email": ab.email,
						"mobile_no": ab.mobile_no,
						"stall_number": ab.stall_number,
						"payment_status": ab.payment_status,
						"payment_mode": ab.payment_mode,
						"creation": str(ab.creation or ""),
					}
				}

			if is_new_registration and not allow_existing and not allow_new:
				ex = user_regs[0]
				frappe.local.response["http_status_code"] = 409
				return {
					"status": "error",
					"error_type": "already_registered",
					"message": f"Already registered! Exhibitor already exists with Registration ID '{ex.registration_id}'.",
					"details": {
						"registration_id": ex.registration_id,
						"full_name": ex.full_name,
						"company_name": ex.company_name,
						"email": ex.email,
						"mobile_no": ex.mobile_no,
						"stall_number": ex.stall_number or None,
						"payment_status": ex.payment_status,
						"payment_mode": ex.payment_mode,
						"creation": str(ex.creation or ""),
					}
				}

	# Process logo & payment/proof image if provided
	company_logo = save_image_from_base64_or_url(
		raw_logo,
		file_name_prefix=f"logo_{mobile_no[-4:] if len(mobile_no) >= 4 else 'stall'}"
	)
	saved_image = save_image_from_base64_or_url(
		raw_image,
		file_name_prefix=f"cnr_{mobile_no[-4:] if len(mobile_no) >= 4 else 'stall'}"
	) if (raw_image or (getattr(frappe, "request", None) and getattr(frappe.request, "files", None))) else ""

	# Ensure Frappe User account exists
	ensure_frappe_user(email, full_name, mobile_no, role="Website User")
	if company_logo:
		try:
			frappe.db.set_value("User", email, "user_image", company_logo)
		except Exception:
			pass

	cache = frappe.cache()
	now_dt = now_datetime()
	now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
	now_ms = now_dt.strftime("%Y-%m-%d %H:%M:%S.%f")

	booked_results = []
	total_amount = 0.0
	total_base_amount = 0.0
	total_tax_amount = 0.0
	is_online = (not is_block and payment_mode == "Online" and not reference_id)
	is_paid = (not is_block and payment_status == "Paid" and not create_order and not is_online)
	booking_status = "Blocked" if is_block else ("Confirmed" if is_paid else "Registered")
	actual_pay_status = payment_status if is_block else ("Paid" if is_paid else "Pending")

	now_dt = now_datetime()
	admin_hold_mins = get_stall_hold_duration_minutes()
	admin_hold_secs = int(admin_hold_mins * 60)
	hold_expires_at = now_dt + timedelta(minutes=admin_hold_mins) if is_online else None

	# Book / Hold each stall
	for st_num in stall_list:
		st_doc = stall_docs[st_num]
		tier = st_doc.tier or "Regular"
		tier_info = get_tier_details(tier)
		base_price = flt(tier_info.get("base_price") or tier_info.get("price") or st_doc.price)
		gst_pct = flt(tier_info.get("gst_percent", 18.0))
		custom_amt = data.get("amount")
		if custom_amt is not None and len(stall_list) == 1:
			amount = flt(custom_amt)
			base_price = round(amount / (1.0 + gst_pct / 100.0), 2)
			tax_amount = round(amount - base_price, 2)
		else:
			tax_amount = round(base_price * (gst_pct / 100.0), 2)
			amount = round(base_price + tax_amount, 2)

		total_amount += amount
		total_base_amount += base_price
		total_tax_amount += tax_amount

		reg_id = generate_stall_id(cache)
		pay_id = reference_id or (f"BLOCK-{reg_id}" if is_block else (f"CASH-{reg_id}" if payment_mode == "Cash" and is_paid else (f"ONLINE-ADM-{reg_id}" if is_paid else "")))

		reg_record = {
			"doctype": "ConnectFest Registration",
			"name": reg_id,
			"registration_id": reg_id,
			"full_name": full_name,
			"company_name": company_name,
			"company_logo": company_logo,
			"location": location,
			"bill": bill,
			"gst": gst,
			"mobile_no": mobile_no,
			"email": email,
			"is_bni_member": 1 if is_bni_member else 0,
			"region_name": (region_name or "Chennai") if is_bni_member else "",
			"chapter_name": (chapter_name or "Connect Chapter") if is_bni_member else "",
			"industry": industry,
			"segment": segment,
			"source_of_info": source_of_info,
			"stall_number": st_num,
			"stall_category": tier,
			"amount": amount,
			"payment_status": actual_pay_status,
			"payment_mode": payment_mode,
			"razorpay_order_id": remarks or (f"admin_block_{reg_id}" if is_block else f"admin_order_{reg_id}"),
			"razorpay_payment_id": pay_id,
			"razorpay_signature": "admin_blocked" if is_block else ("admin_verified" if is_paid else ""),
			"payment_date": now_str if is_paid else None,
			"utr_number": utr_number,
			"payment_image": saved_image,
			"remarks": remarks,
			"status": "Registered",
			"creation": now_ms,
			"modified": now_ms,
			"modified_by": frappe.session.user or "Administrator",
			"owner": "Administrator",
			"docstatus": 0,
			"idx": 0,
		}

		doc = frappe.get_doc(reg_record)
		doc.flags.ignore_permissions = True
		doc.insert()

		actual_reg_id = doc.registration_id or doc.name
		reg_record["name"] = doc.name
		reg_record["registration_id"] = actual_reg_id
		set_cached_record(cache, f"{STALL_CACHE_PREFIX}{actual_reg_id}", reg_record)

		if is_block:
			# Admin Block Mode: mark stall Blocked and store exhibitor/member details
			frappe.db.set_value(
				"ConnectFest Stall",
				st_num,
				{
					"status": "Blocked",
					"is_blocked_by_admin": 1,
					"blocked_reason": remarks or f"Blocked by Admin for {full_name} ({company_name})",
					"booked_by_registration": actual_reg_id,
					"booked_by_name": full_name,
					"booked_by_company": company_name,
					"booked_by_email": email,
					"booked_by_mobile": mobile_no,
					"payment_mode": "Block",
					"hold_token": None,
					"hold_expires_at": None,
				},
				update_modified=True,
			)
			cache.delete(cache.make_key(f"{STALL_LOCK_PREFIX}{st_num}"))
			try:
				from connectfest.services.realtime import broadcast_stall_update
				broadcast_stall_update(
					st_num,
					"Blocked",
					{
						"booked_by_registration": actual_reg_id,
						"booked_by_name": full_name,
						"booked_by_company": company_name,
						"payment_mode": "Block",
					}
				)
			except Exception:
				pass
		elif is_paid:
			# Cash / Direct Confirmed Booking
			frappe.db.set_value(
				"ConnectFest Stall",
				st_num,
				{
					"status": "Booked",
					"is_blocked_by_admin": 0,
					"blocked_reason": None,
					"booked_by_registration": actual_reg_id,
					"booked_by_name": full_name,
					"booked_by_company": company_name,
					"booked_by_email": email,
					"booked_by_mobile": mobile_no,
					"payment_mode": payment_mode,
					"hold_token": None,
					"hold_expires_at": None,
				},
				update_modified=True,
			)
			cache.delete(cache.make_key(f"{STALL_LOCK_PREFIX}{st_num}"))
			try:
				from connectfest.services.realtime import broadcast_stall_update
				broadcast_stall_update(
					st_num,
					"Booked",
					{
						"booked_by_registration": actual_reg_id,
						"booked_by_name": full_name,
						"booked_by_company": company_name,
						"payment_mode": payment_mode,
					}
				)
			except Exception:
				pass
		elif is_online:
			# Online Payment: BookMyShow-style 10-minute HOLD!
			st_hold_token = f"HLD-ADM-{uuid.uuid4().hex[:12].upper()}"
			frappe.db.set_value(
				"ConnectFest Stall",
				st_num,
				{
					"status": "Hold",
					"hold_token": st_hold_token,
					"hold_expires_at": hold_expires_at,
					"is_blocked_by_admin": 0,
					"blocked_reason": None,
					"booked_by_registration": actual_reg_id,
					"booked_by_name": full_name,
					"booked_by_company": company_name,
					"booked_by_email": email,
					"booked_by_mobile": mobile_no,
					"payment_mode": "Online",
				},
				update_modified=True,
			)
			# Authoritative Redis Lock (600 seconds)
			try:
				raw_lock_key = cache.make_key(f"{STALL_LOCK_PREFIX}{st_num}")
				lock_data = {
					"token": st_hold_token,
					"stall_number": st_num,
					"name": full_name,
					"company": company_name,
					"email": email,
					"mobile": mobile_no,
					"registration": actual_reg_id,
					"mode": "Online",
					"admin": True,
				}
				cache.set(raw_lock_key, json.dumps(lock_data), ex=admin_hold_secs)
			except Exception:
				pass

			try:
				from connectfest.services.realtime import broadcast_stall_update
				broadcast_stall_update(
					st_num,
					"Hold",
					{
						"tier": tier,
						"price": amount,
						"hold_expires_at": str(hold_expires_at),
						"booked_by_company": company_name,
						"booked_by_name": full_name,
						"payment_mode": "Online",
					}
				)
			except Exception:
				pass

		booked_results.append({
			"registration_id": actual_reg_id,
			"stall_number": st_num,
			"tier": tier,
			"base_amount": base_price,
			"gst_percent": gst_pct,
			"tax_amount": tax_amount,
			"amount": amount,
			"total_amount": amount,
			"dimensions": st_doc.dimensions,
			"zone": st_doc.zone,
			"payment_mode": payment_mode,
			"payment_status": actual_pay_status,
			"status": "Hold (10 mins)" if is_online else booking_status,
			"receipt_id": pay_id,
		})

	cnr_member_id = _update_cnr_member_booking(
		mobile_no=mobile_no,
		email=email,
		full_name=full_name,
		company_name=company_name,
		industry=industry,
		chapter_name=chapter_name,
		stall_list=stall_list,
		utr_number=utr_number,
		image=saved_image,
		remarks=remarks,
		is_bni_member=is_bni_member,
		allow_merge=(allow_new or allow_existing),
	)

	frappe.db.commit()
	invalidate_stalls_cache()

	# Send Confirmation Email for Paid bookings
	if is_paid:
		try:
			from connectfest.services.notifications import send_booking_confirmation_email
			send_booking_confirmation_email(
				email=email,
				full_name=full_name,
				company_name=company_name,
				registration_id=booked_results[0]["registration_id"] if booked_results else "",
				stall_numbers=", ".join(stall_list),
				stall_category=stall_docs[stall_list[0]].tier if stall_list else "Exhibitor",
				amount=total_amount,
				payment_mode=payment_mode,
				receipt_id=booked_results[0].get("receipt_id") if booked_results else "",
				payment_date=now_str
			)
		except Exception:
			pass

	if is_online and len(stall_list) == 1 and booked_results:
		from connectfest.services.payments import create_razorpay_order
		st_num = stall_list[0]
		first_reg_id = booked_results[0]["registration_id"]
		order_res = create_razorpay_order(
			registration_id=first_reg_id,
			stall_number=st_num,
			is_internal=True
		)
		if order_res.get("status") == "success":
			frappe.db.set_value("ConnectFest Registration", first_reg_id, {
				"payment_status": "Pending",
				"payment_mode": "Online",
				"razorpay_order_id": (order_res.get("order") or {}).get("id") or "",
			})
			from connectfest.services.common import update_registration_hmac
			update_registration_hmac(first_reg_id)
			frappe.db.commit()
			return {
				"status": "success",
				"action": "hold_and_order_created",
				"message": f"Stall '{st_num}' placed on {admin_hold_mins}-MINUTE HOLD for Online Payment. Proceed with online payment before the timer expires.",
				"registration_id": first_reg_id,
				"stall_number": st_num,
				"amount": total_amount,
				"payment_mode": "Online",
				"payment_status": "Pending",
				"hold_expires_at": str(hold_expires_at),
				"expires_in_seconds": admin_hold_secs,
				"hold_duration_minutes": admin_hold_mins,
				"order": order_res.get("order"),
				"customer": order_res.get("customer"),
			}
		else:
			return order_res


	action_msg = (
		f"Successfully blocked {len(booked_results)} stall(s) for {full_name} ({email})."
		if is_block
		else f"Successfully booked {len(booked_results)} stall(s) for {full_name} ({email}) with {payment_mode} payment."
	)

	return {
		"status": "success",
		"action": "blocked" if is_block else "booked",
		"message": action_msg,
		"user": {
			"full_name": full_name,
			"email": email,
			"mobile_no": mobile_no,
			"company_name": company_name,
			"company_logo": company_logo,
			"location": location,
			"bill": bill,
			"gst": gst,
			"is_bni_member": bool(is_bni_member),
			"region_name": region_name,
			"chapter_name": chapter_name,
			"industry": industry,
			"segment": segment,
			"source_of_info": source_of_info,
		},
		"billing": {
			"bill_to": bill or company_name or full_name,
			"gst_number": gst or "",
			"total_base_amount": round(total_base_amount, 2),
			"total_tax_amount": round(total_tax_amount, 2),
			"total_amount": round(total_amount, 2),
			"currency": "INR",
		},
		"payment_mode": payment_mode,
		"payment_status": "Pending" if is_block else payment_status,
		"utr_number": utr_number,
		"image": saved_image,
		"remarks": remarks,
		"cnr_member_updated": cnr_member_id,
		"total_stalls": len(booked_results),
		"total_amount": round(total_amount, 2),
		"stalls": booked_results,
		"registration_ids": [b["registration_id"] for b in booked_results],
	}


