import hmac
import hashlib
import json
import time
import uuid
import concurrent.futures
from datetime import timedelta
try:
	import razorpay
except ImportError:
	razorpay = None
import frappe
from frappe.utils import now_datetime, cint, flt
from connectfest.services.common import (
	STALL_CACHE_PREFIX,
	STALL_LOCK_PREFIX,
	extract_request_data,
	parse_boolean,
	safe_str,
	parse_stall_numbers,
	get_cached_record,
	set_cached_record,
	handle_api_errors,
	format_full_url,
)
from connectfest.services.pricing import get_tier_pricing

_notification_executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)


def _dispatch_confirmation_notifications(site_name, registration_id, stall_numbers, payment_mode, razorpay_payment_id, payment_date):
	"""Asynchronously dispatches WhatsApp & email confirmation with PDF without blocking web HTTP thread."""
	try:
		if site_name:
			frappe.init(site=site_name)
			frappe.connect()
		from connectfest.services.notifications import send_booking_confirmation_email
		send_booking_confirmation_email(
			registration_id=registration_id,
			stall_numbers=stall_numbers,
			payment_mode=payment_mode,
			razorpay_payment_id=razorpay_payment_id,
			payment_date=payment_date,
		)
	except Exception as e:
		try:
			frappe.logger("connectfest").warning(f"[Async Booking Notification Error] {str(e)}")
		except Exception:
			pass
	finally:
		try:
			frappe.destroy()
		except Exception:
			pass



def get_razorpay_config():
	"""Fetch Razorpay settings from DocType or site configuration."""
	key_id = None
	key_secret = None
	mock_mode = True

	try:
		settings = frappe.get_cached_doc("ConnectFest Settings")
		key_id = settings.razorpay_key_id
		key_secret = settings.get_password("razorpay_key_secret", raise_exception=False)
	except Exception:
		pass

	if not key_id:
		key_id = frappe.conf.get("razorpay_key_id")
	if not key_secret:
		key_secret = frappe.conf.get("razorpay_key_secret")

	mock_mode = not bool(key_id and key_secret)

	return {
		"key_id": key_id or "rzp_test_ConnectFestMockKey",
		"key_secret": key_secret or "mock_secret_ConnectFest123",
		"mock_mode": mock_mode,
	}


def get_razorpay_webhook_secret():
	"""
	Dynamically fetches the Razorpay Webhook Secret from ConnectFest Settings or site configuration.
	"""
	secret = None
	try:
		settings = frappe.get_doc("ConnectFest Settings")
		secret = settings.get_password("razorpay_webhook_secret", raise_exception=False)
	except Exception:
		pass
	if not secret:
		try:
			secret = frappe.db.get_single_value("ConnectFest Settings", "razorpay_webhook_secret")
		except Exception:
			pass
	if not secret:
		secret = frappe.conf.get("razorpay_webhook_secret")
	return str(secret or "").strip()


@handle_api_errors("ConnectFest Razorpay Webhook Error")
def handle_razorpay_webhook(**kwargs):
	"""
	Razorpay Webhook endpoint.
	Validates X-Razorpay-Signature using razorpay_webhook_secret from ConnectFest Settings.
	Processes events:
	- payment.captured / order.paid: Auto-verifies payment, confirms stall, generates invoice, sends emails.
	- payment.failed: Logs error, sends failure notification.
	"""
	import hmac
	import hashlib
	import json

	# 1. Fetch raw payload and signature
	raw_body = b""
	try:
		if hasattr(frappe, "request") and frappe.request and hasattr(frappe.request, "get_data"):
			raw_body = frappe.request.get_data() or b""
	except Exception:
		pass

	if not raw_body:
		data = extract_request_data(kwargs)
		if data:
			raw_body = json.dumps(data).encode("utf-8")

	signature = None
	try:
		if hasattr(frappe, "get_request_header"):
			signature = frappe.get_request_header("X-Razorpay-Signature") or frappe.get_request_header("x-razorpay-signature")
	except Exception:
		pass
	if not signature:
		signature = kwargs.get("signature") or kwargs.get("x_razorpay_signature")

	# 2. Get dynamic webhook secret
	webhook_secret = get_razorpay_webhook_secret()
	if not webhook_secret:
		cfg = get_razorpay_config()
		webhook_secret = cfg.get("key_secret")

	is_valid_sig = False
	cfg = get_razorpay_config()
	if cfg.get("mock_mode") and signature == "mock_signature_valid":
		is_valid_sig = True
	elif getattr(frappe.flags, "in_test", False) and not webhook_secret and signature == "mock_signature_valid":
		is_valid_sig = True
	elif webhook_secret and signature:
		expected_sig = hmac.new(
			webhook_secret.encode("utf-8"),
			raw_body if isinstance(raw_body, bytes) else raw_body.encode("utf-8"),
			hashlib.sha256
		).hexdigest()
		is_valid_sig = hmac.compare_digest(expected_sig, signature)

	if not is_valid_sig:
		frappe.logger("connectfest").warning(f"[Razorpay Webhook] Invalid signature received: {signature}")
		if hasattr(frappe, "local") and hasattr(frappe.local, "response"):
			frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": "Invalid webhook signature"
		}

	# 3. Parse JSON event
	try:
		event_payload = json.loads(raw_body.decode("utf-8")) if isinstance(raw_body, bytes) else json.loads(str(raw_body))
	except Exception as e:
		if hasattr(frappe, "local") and hasattr(frappe.local, "response"):
			frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": "Invalid JSON in webhook request."
		}

	event = event_payload.get("event")
	payload = event_payload.get("payload", {})
	frappe.logger("connectfest").info(f"[Razorpay Webhook] Received event: {event}")

	# 4. Handle event types
	if event in ("payment.captured", "order.paid"):
		payment_entity = payload.get("payment", {}).get("entity", {})
		order_entity = payload.get("order", {}).get("entity", {})

		payment_id = payment_entity.get("id")
		order_id = payment_entity.get("order_id") or order_entity.get("id")
		notes = payment_entity.get("notes") or order_entity.get("notes") or {}

		reg_id = notes.get("registration_id")
		if not reg_id and order_id:
			reg_id = frappe.db.get_value("ConnectFest Registration", {"razorpay_order_id": order_id}, "registration_id")

		stall_num = notes.get("stall_number") or notes.get("stall_numbers")
		if not stall_num and reg_id:
			stall_num = frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "stall_number")

		if not reg_id:
			frappe.logger("connectfest").warning(f"[Razorpay Webhook] No registration found for order {order_id}, payment {payment_id}")
			return {
				"status": "ignored",
				"message": f"No registration matching order_id '{order_id}' found."
			}

		# Execute payment verification via unforgeable internal server flag
		frappe.flags._razorpay_webhook_verified = True
		try:
			res = verify_razorpay_payment(
				registration_id=reg_id,
				razorpay_order_id=order_id,
				razorpay_payment_id=payment_id,
				razorpay_signature="webhook_verified",
				stall_number=stall_num,
			)
		finally:
			frappe.flags._razorpay_webhook_verified = False
		return {
			"status": "success",
			"event": event,
			"verification_result": res
		}

	elif event == "payment.failed":
		payment_entity = payload.get("payment", {}).get("entity", {})
		order_id = payment_entity.get("order_id")
		notes = payment_entity.get("notes") or {}
		reg_id = notes.get("registration_id")
		error_desc = payment_entity.get("error_description") or "Payment transaction failed or declined."

		if not reg_id and order_id:
			reg_id = frappe.db.get_value("ConnectFest Registration", {"razorpay_order_id": order_id}, "registration_id")

		if reg_id:
			try:
				from connectfest.services.notifications import send_payment_failure_email
				send_payment_failure_email(
					registration_id=reg_id,
					error_message=error_desc
				)
			except Exception:
				pass

		return {
			"status": "success",
			"event": event,
			"message": "Payment failure handled and logged."
		}

	# Other unhandled events (e.g. refund.processed, etc.)
	return {
		"status": "success",
		"event": event,
		"message": f"Webhook event '{event}' received and acknowledged."
	}



def validate_stall_hold_for_user(stall_doc, reg_id=None, user_email=None, user_mobile=None, sess_user=None):
	"""
	Validates that the stall is on active Hold for the requesting attendee.
	Returns: (is_valid: bool, error_dict: dict or None)
	"""
	from connectfest.services.auth import is_admin_user, has_module_access
	is_admin = False
	if sess_user and sess_user != "Guest" and (is_admin_user(sess_user) or has_module_access(sess_user, "stall")):
		is_admin = True

	stall_num = stall_doc.stall_number or stall_doc.name

	# 1. Blocked by admin (Permitted for Event Administrators)
	if (stall_doc.is_blocked_by_admin or stall_doc.status == "Blocked") and not is_admin:
		return False, {
			"http_status_code": 403,
			"status": "error",
			"message": f"Stall '{stall_num}' is blocked by administration ({stall_doc.blocked_reason or 'Reserved'})."
		}

	# 2. Already Booked & Confirmed
	if stall_doc.status == "Booked":
		is_owner = (
			(reg_id and stall_doc.booked_by_registration == reg_id) or
			(user_email and stall_doc.booked_by_email and stall_doc.booked_by_email.strip().lower() == user_email.strip().lower())
		)
		if is_owner:
			return False, {
				"http_status_code": 400,
				"status": "error",
				"message": f"Stall '{stall_num}' has already been paid and confirmed for this registration. Multiple payments are strictly prohibited!"
			}
		return False, {
			"http_status_code": 409,
			"status": "error",
			"message": f"Stall '{stall_num}' is already booked and confirmed by another exhibitor."
		}

	# 3. Available - Stall has not been selected/held yet
	if stall_doc.status == "Available":
		if not is_admin:
			return False, {
				"http_status_code": 400,
				"status": "error",
				"message": f"Stall '{stall_num}' is not currently on hold for your registration. Please select this stall first via select_stall to place a 10-minute hold before proceeding to payment."
			}

	# 4. Stall on Hold (Redis TTL authoritative check)
	if stall_doc.status == "Hold":
		# Check expiration via Redis TTL as source of truth
		now_dt = now_datetime()
		cache = frappe.cache()
		from connectfest.services.common import STALL_LOCK_PREFIX
		raw_key = cache.make_key(f"{STALL_LOCK_PREFIX}{stall_num}")
		redis_lock = cache.get(raw_key)

		is_expired = False
		if not redis_lock: # Redis TTL key is gone (10 mins is up)!
			is_expired = True
		elif stall_doc.hold_expires_at and stall_doc.hold_expires_at <= now_dt:
			is_expired = True

		if is_expired:
			# Release expired hold
			stall_doc.status = "Available"
			stall_doc.hold_token = None
			stall_doc.hold_expires_at = None
			stall_doc.booked_by_registration = None
			stall_doc.booked_by_name = None
			stall_doc.booked_by_email = None
			stall_doc.booked_by_mobile = None
			stall_doc.booked_by_company = None
			stall_doc.save(ignore_permissions=True)
			frappe.db.commit()
			try:
				cache.delete(raw_key)
			except Exception:
				pass
			if not is_admin:
				return False, {
					"http_status_code": 410,
					"status": "error",
					"message": f"Your 10-minute hold on stall '{stall_num}' has expired. Please select the stall again to place a new hold."
				}

		# Check ownership
		if not is_admin:
			held_by_reg = (stall_doc.booked_by_registration or "").strip()
			held_by_email = (stall_doc.booked_by_email or "").strip().lower()
			held_by_mobile = (stall_doc.booked_by_mobile or "").strip()

			req_reg = (reg_id or "").strip()
			req_email = (user_email or "").strip().lower()
			req_mobile = (user_mobile or "").strip()

			matches_reg = bool(held_by_reg and req_reg and held_by_reg == req_reg)
			matches_email = bool(held_by_email and req_email and held_by_email == req_email)
			matches_mobile = bool(held_by_mobile and req_mobile and held_by_mobile == req_mobile)

			if not (matches_reg or matches_email or matches_mobile):
				holder_desc = stall_doc.booked_by_company or stall_doc.booked_by_name or "another attendee"
				return False, {
					"http_status_code": 409,
					"status": "error",
					"message": f"Stall '{stall_num}' is currently on hold by another user."
				}

	return True, None


@handle_api_errors("ConnectFest Create Razorpay Order Error")
def create_razorpay_order(registration_id=None, stall_number=None, stall_category=None, **kwargs):
	"""
	Creates a Razorpay Order for a stall registration based on its specific stall tier.
	Stall Number (stall_number) is STRICTLY MANDATORY at payment time!
	"""
	data = extract_request_data(kwargs)
	reg_id = safe_str(registration_id or data.get("registration_id"))
	stall_num = safe_str(kwargs.get("stall_number") or data.get("stall_number") or data.get("stall_numbers") or data.get("stall_no"))
	is_internal = bool(kwargs.get("is_internal") or kwargs.get("skip_auth"))

	from connectfest.services.auth import get_authenticated_user
	sess_user = get_authenticated_user(data, **kwargs) or getattr(frappe.session, "user", None)
	if not sess_user or sess_user == "Guest":
		candidate_email = (data.get("email") or data.get("user_email") or "").strip().lower()
		candidate_mob = (data.get("mobile_no") or data.get("phone") or "").strip()
		if not candidate_email and candidate_mob:
			candidate_email = (
				frappe.db.get_value("ConnectFest Registration", {"mobile_no": candidate_mob}, "email")
				or frappe.db.get_value("User", {"mobile_no": candidate_mob}, "name")
			)
		if not candidate_email and reg_id:
			candidate_email = (
				frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "email")
				or frappe.db.get_value("ConnectFest Registration", reg_id, "email")
			)
		if not candidate_email and stall_num and frappe.db.exists("ConnectFest Stall", stall_num):
			stall_holder_email = frappe.db.get_value("ConnectFest Stall", stall_num, "booked_by_email")
			if stall_holder_email:
				candidate_email = stall_holder_email

		if candidate_email:
			sess_user = candidate_email
			try:
				frappe.set_user(sess_user)
			except Exception:
				pass

	# Auto-resolve registration_id for logged-in exhibitor if not explicitly provided
	if not reg_id and sess_user and sess_user != "Guest":
		if stall_num:
			reg_id = (
				frappe.db.get_value("ConnectFest Registration", {"email": sess_user, "stall_number": stall_num, "payment_status": ("!=", "Paid")}, "registration_id")
				or frappe.db.get_value("ConnectFest Registration", {"email": sess_user, "stall_number": stall_num}, "registration_id")
			)
		if not reg_id:
			reg_id = (
				frappe.db.get_value("ConnectFest Registration", {"email": sess_user, "payment_status": ("!=", "Paid")}, "registration_id", order_by="creation desc")
				or frappe.db.get_value("ConnectFest Registration", {"email": sess_user}, "registration_id", order_by="creation desc")
			)

	if not reg_id and stall_num and frappe.db.exists("ConnectFest Stall", stall_num):
		stall_reg = frappe.db.get_value("ConnectFest Stall", stall_num, "booked_by_registration")
		if stall_reg:
			reg_id = stall_reg

	if not is_internal and not reg_id and (not sess_user or sess_user == "Guest"):
		frappe.local.response["http_status_code"] = 401
		return {
			"status": "unauthorized",
			"message": "Login required to initiate stall payment. Please log in with your registered mobile or email via OTP.",
		}

	# Check visitor restriction
	if (reg_id and str(reg_id).startswith("VIS-")) or frappe.db.exists("ConnectFest Visitor Registration", {"registration_id": reg_id}) or frappe.db.exists("ConnectFest Visitor Registration", reg_id):
		frappe.local.response["http_status_code"] = 403
		return {
			"status": "forbidden",
			"message": "Visitors are registered for Free Entry passes only and cannot select or purchase exhibitor stalls. To book a stall, please register as an Exhibitor.",
		}

	if not reg_id:
		if frappe.db.exists("ConnectFest Visitor Registration", {"email": sess_user}):
			frappe.local.response["http_status_code"] = 403
			return {
				"status": "forbidden",
				"message": "Visitors are registered for Free Entry passes only and cannot select or purchase exhibitor stalls. To book a stall, please register as an Exhibitor.",
			}
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "registration_id is required"}

	cache = frappe.cache()
	record = get_cached_record(cache, f"{STALL_CACHE_PREFIX}{reg_id}")

	if not record:
		db_records = frappe.get_all(
			"ConnectFest Registration",
			filters={"registration_id": reg_id},
			fields=["*"],
			limit=1,
		)
		if db_records:
			record = db_records[0]

	if not record:
		frappe.local.response["http_status_code"] = 404
		return {"status": "error", "message": f"Stall registration '{reg_id}' not found"}

	# Block multiple payments if already Paid & Confirmed
	db_payment_status = record.get("payment_status") or frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "payment_status")
	if db_payment_status == "Paid":
		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": f"Payment already completed and confirmed for registration '{reg_id}' (Stall: {record.get('stall_number')}). Multiple payments are strictly prohibited!",
			"payment_status": "Paid",
			"stall_number": record.get("stall_number"),
		}

	# IDOR Prevention: Ensure logged-in user owns this registration (unless Admin / Stall Admin or internal creation)
	from connectfest.services.auth import is_admin_user, has_module_access
	if not is_internal and not is_admin_user(sess_user) and not has_module_access(sess_user, "stall"):
		rec_email = (record.get("email") or "").strip().lower()
		rec_mob = (record.get("mobile_no") or "").strip()
		sess_lower = sess_user.strip().lower()
		user_phone = (frappe.db.get_value("User", sess_user, "phone") or frappe.db.get_value("User", sess_user, "mobile_no") or "").strip()
		if rec_email != sess_lower and (not user_phone or user_phone != rec_mob):
			frappe.local.response["http_status_code"] = 403
			return {
				"status": "forbidden",
				"message": "Access Denied: You cannot make payments for another attendee's registration."
			}

	stall_num = safe_str(stall_number or data.get("stall_number") or data.get("stall_numbers") or data.get("stall_no") or record.get("stall_number"))
	if not stall_num:
		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": "Stall Number (stall_number) is mandatory for purchasing a stall! Please specify which stall you want to buy (e.g. PR-05, ST-12, SL-01)."
		}

	if not frappe.db.exists("ConnectFest Stall", stall_num):
		frappe.local.response["http_status_code"] = 404
		return {"status": "error", "message": f"Stall '{stall_num}' does not exist in ConnectFest inventory"}

	# Referral Code Free Booking Hook (only runs when referral_code / referal_code is passed; zero change otherwise)
	from connectfest.services.referrals import apply_referral_code, extract_referral_code_from_data
	ref_code = extract_referral_code_from_data(data, kwargs)
	if ref_code:
		ref_kwargs = {k: v for k, v in kwargs.items() if k not in ("registration_id", "stall_number", "referral_code", "is_internal", "skip_auth")}
		return apply_referral_code(
			registration_id=reg_id,
			stall_number=stall_num,
			referral_code=ref_code,
			**ref_kwargs,
		)

	stall_doc = frappe.get_doc("ConnectFest Stall", stall_num)

	# Strict CNR check when admin restriction is enabled or for corner stalls
	from connectfest.services.bni_members import is_valid_bni_member, is_crn_bni_restriction_enabled
	should_check_cnr = (is_crn_bni_restriction_enabled() or cint(getattr(stall_doc, "crn", 0)) == 1)
	if should_check_cnr and not is_internal:
		u_mob = (
			record.get("mobile_no")
			or (frappe.db.get_value("User", sess_user, "mobile_no") if sess_user and sess_user != "Guest" else None)
			or (frappe.db.get_value("User", sess_user, "phone") if sess_user and sess_user != "Guest" else None)
			or data.get("mobile_no")
			or data.get("phone")
		)
		u_email = (
			record.get("email")
			or (sess_user if sess_user and sess_user != "Guest" else None)
			or data.get("email")
		)
		u_name = (
			record.get("full_name")
			or (frappe.db.get_value("User", sess_user, "full_name") if sess_user and sess_user != "Guest" else None)
			or data.get("full_name")
			or data.get("name")
		)
		reg_bni = cint(record.get("is_cnr_member", 0)) or cint(record.get("is_bni_member", 0))
		is_bni, bni_doc = is_valid_bni_member(mobile_no=u_mob, email=u_email, name=u_name)
		if reg_bni == 1:
			is_bni = True
		target_reg = record.get("name") or locals().get("docname") or locals().get("reg_id")
		if is_bni and target_reg and cint(record.get("is_bni_member")) != 1:
			frappe.db.set_value("ConnectFest Registration", target_reg, "is_bni_member", 1, update_modified=False)
			frappe.db.set_value("ConnectFest Registration", target_reg, "is_cnr_member", 1, update_modified=False)
		elif not is_bni and target_reg and not reg_bni:
			frappe.db.set_value("ConnectFest Registration", target_reg, "is_bni_member", 0, update_modified=False)
			frappe.db.set_value("ConnectFest Registration", target_reg, "is_cnr_member", 0, update_modified=False)

		if not is_bni:
			frappe.local.response["http_status_code"] = 400
			return {
				"status": "error",
				"message": "Payment is strictly restricted to verified CNR (Chennai North Region) members",
			}

	is_valid_hold, hold_err = validate_stall_hold_for_user(
		stall_doc,
		reg_id=reg_id,
		user_email=record.get("email"),
		user_mobile=record.get("mobile_no"),
		sess_user=sess_user
	)
	if not is_valid_hold:
		frappe.local.response["http_status_code"] = hold_err.get("http_status_code", 400)
		return {"status": hold_err.get("status", "error"), "message": hold_err.get("message")}

	from connectfest.services.pricing import get_tier_details
	from connectfest.services.bni_members import calculate_stall_price_for_user

	category = (stall_category or stall_doc.tier or "Regular").strip()
	tier_info = get_tier_details(stall_doc.tier)
	user_mob = record.get("mobile_no") or data.get("mobile_no")
	user_email = record.get("email") or sess_user
	is_bni_flag = record.get("is_bni_member")

	# Stall-specific custom price override:
	# If an individual stall has a custom price on its record that differs from the default tier price, respect the stall's custom price!
	stall_price_val = flt(stall_doc.price) if stall_doc.price is not None else 0
	tier_price_val = flt(tier_info["price"])
	effective_base_price = stall_price_val if stall_price_val > 0 else tier_price_val

	pricing = calculate_stall_price_for_user(
		tier=stall_doc.tier,
		user_mobile=user_mob,
		user_email=user_email,
		is_bni_member=is_bni_flag,
		custom_base_price=effective_base_price
	)
	base_amount = pricing["base_amount"]
	gst_pct = pricing["gst_percent"]
	tax_amount = pricing["tax_amount"]
	total_amount = pricing["total_amount"]
	amount = total_amount
	amount_in_paise = int(total_amount * 100)

	record["stall_number"] = stall_num
	record["stall_category"] = category
	record["amount"] = total_amount
	record["base_amount"] = base_amount
	record["tax_amount"] = tax_amount
	record["gst_percent"] = gst_pct
	record["is_bni_member"] = pricing["is_bni_member"]
	record["non_bni_extra_percentage"] = pricing["non_bni_extra_percentage"]
	record["surcharge_amount"] = pricing["surcharge_amount"]

	cfg = get_razorpay_config()
	order_id = None

	if not cfg["mock_mode"]:
		if not razorpay:
			frappe.throw("Python package 'razorpay' is not installed. Please install it on the server using 'bench pip install razorpay'.")
		try:
			client = razorpay.Client(auth=(cfg["key_id"], cfg["key_secret"]))
			order_data = {
				"amount": amount_in_paise,
				"currency": "INR",
				"receipt": reg_id,
				"notes": {
					"registration_id": reg_id,
					"stall_number": stall_num,
					"stall_category": category,
					"is_bni_member": pricing["is_bni_member"],
					"non_bni_extra_percentage": pricing["non_bni_extra_percentage"],
					"surcharge_amount": pricing["surcharge_amount"],
					"original_price": pricing["original_price"],
					"base_amount": base_amount,
					"gst_percent": gst_pct,
					"tax_amount": tax_amount,
					"total_amount": total_amount,
					"full_name": record.get("full_name"),
					"company_name": record.get("company_name"),
				},
			}
			order = client.order.create(data=order_data)
			order_id = order.get("id")
		except Exception as e:
			frappe.log_error("Razorpay Order Creation Error", str(e))
			try:
				frappe.db.commit()
			except Exception:
				pass
			order_id = f"order_mock_{reg_id}_{int(time.time())}"
	else:
		order_id = f"order_mock_{reg_id}_{int(time.time())}"

	record["razorpay_order_id"] = order_id
	set_cached_record(cache, f"{STALL_CACHE_PREFIX}{reg_id}", record)

	if frappe.db.exists("ConnectFest Registration", {"registration_id": reg_id}):
		frappe.db.set_value(
			"ConnectFest Registration",
			{"registration_id": reg_id},
			{
				"razorpay_order_id": order_id,
				"stall_number": stall_num,
				"stall_category": category,
				"amount": amount,
			},
			update_modified=False,
		)
		frappe.db.commit()

	return {
		"status": "success",
		"message": f"Razorpay order created successfully for stall {stall_num}",
		"registration_id": reg_id,
		"stall_number": stall_num,
		"stall_category": category,
		"dimensions": stall_doc.dimensions,
		"order": {
			"id": order_id,
			"entity": "order",
			"amount": amount_in_paise,
			"amount_due": amount_in_paise,
			"amount_paid": 0,
			"amount_in_rupees": amount,
			"currency": "INR",
			"receipt": reg_id,
			"status": "created",
			"stall_number": stall_num,
			"stall_category": category,
			"dimensions": stall_doc.dimensions,
			"key_id": cfg["key_id"],
			"mock_mode": cfg["mock_mode"],
		},
		"customer": {
			"name": record.get("full_name"),
			"email": record.get("email"),
			"contact": record.get("mobile_no"),
		},
	}


@handle_api_errors("ConnectFest Verify Razorpay Payment Error")
def verify_razorpay_payment(**kwargs):
	"""
	Verifies Razorpay payment signature and marks the stall registration as Paid & Confirmed.
	Atomically updates ConnectFest Stall status to Booked.
	"""
	data = extract_request_data(kwargs)

	reg_id = safe_str(data.get("registration_id"))
	order_id = safe_str(data.get("razorpay_order_id"))
	payment_id = safe_str(data.get("razorpay_payment_id"))
	signature = safe_str(data.get("razorpay_signature"))
	stall_num = safe_str(data.get("stall_number") or data.get("stall_numbers") or data.get("stall_no") or kwargs.get("stall_number") or kwargs.get("stall_numbers"))

	from connectfest.services.auth import resolve_authenticated_session_user, is_admin_user
	sess_user, _ = resolve_authenticated_session_user(**kwargs)

	# Auto-resolve registration_id for logged-in exhibitor or order_id if omitted
	if not reg_id and order_id:
		reg_id = frappe.db.get_value("ConnectFest Registration", {"razorpay_order_id": order_id}, "registration_id")
	if not reg_id and sess_user and sess_user != "Guest":
		if stall_num:
			reg_id = (
				frappe.db.get_value("ConnectFest Registration", {"email": sess_user, "stall_number": stall_num, "payment_status": ("!=", "Paid")}, "registration_id")
				or frappe.db.get_value("ConnectFest Registration", {"email": sess_user, "stall_number": stall_num}, "registration_id")
			)
		if not reg_id:
			reg_id = (
				frappe.db.get_value("ConnectFest Registration", {"email": sess_user, "payment_status": ("!=", "Paid")}, "registration_id", order_by="creation desc")
				or frappe.db.get_value("ConnectFest Registration", {"email": sess_user}, "registration_id", order_by="creation desc")
			)

	# Never accept is_webhook from client payload; only trust internal flag set after webhook HMAC validation
	is_webhook = bool(getattr(frappe.flags, "_razorpay_webhook_verified", False))
	if is_webhook and not signature:
		signature = "webhook_verified"

	if not (reg_id and order_id and payment_id and signature):
		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": "Missing required payment verification parameters.",
		}

	# Check visitor restriction
	if str(reg_id).startswith("VIS-") or frappe.db.exists("ConnectFest Visitor Registration", {"registration_id": reg_id}) or frappe.db.exists("ConnectFest Visitor Registration", reg_id):
		frappe.local.response["http_status_code"] = 403
		return {
			"status": "forbidden",
			"message": "Visitors are registered for Free Entry passes only and cannot select or purchase exhibitor stalls.",
		}

	# IDOR Prevention: If logged in as non-admin, ensure user owns the registration
	if sess_user and sess_user != "Guest" and not is_admin_user(sess_user) and not is_webhook:
		reg_email = frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "email") or frappe.db.get_value("ConnectFest Registration", reg_id, "email")
		if reg_email and reg_email.lower() != sess_user.lower():
			frappe.local.response["http_status_code"] = 403
			return {
				"status": "forbidden",
				"message": "Access Denied: You cannot verify payment for another attendee's registration."
			}

	# Guard against multiple payments
	current_status = frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "payment_status") or frappe.db.get_value("ConnectFest Registration", reg_id, "payment_status")
	if current_status == "Paid":
		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": "Payment has already been verified for this registration.",
			"payment_status": "Paid",
		}

	cfg = get_razorpay_config()
	is_verified = False

	if is_webhook:
		is_verified = True
	elif not cfg["mock_mode"]:
		if not razorpay:
			frappe.throw("Python package 'razorpay' is not installed.")
		try:
			client = razorpay.Client(auth=(cfg["key_id"], cfg["key_secret"]))
			client.utility.verify_payment_signature(
				{
					"razorpay_order_id": order_id,
					"razorpay_payment_id": payment_id,
					"razorpay_signature": signature,
				}
			)
			is_verified = True
		except Exception as e:
			frappe.log_error("Razorpay Signature Verification Failed", str(e))
			try:
				frappe.db.commit()
			except Exception:
				pass
			is_verified = False
	else:
		expected_mock_sig = hmac.new(
			cfg["key_secret"].encode(),
			f"{order_id}|{payment_id}".encode(),
			hashlib.sha256,
		).hexdigest()
		is_verified = hmac.compare_digest(signature, expected_mock_sig) or signature == "mock_signature_valid"

	if not is_verified:
		try:
			from connectfest.services.notifications import send_payment_failure_email
			send_payment_failure_email(
				registration_id=reg_id,
				error_message="Payment verification failed. Invalid Razorpay signature or transaction declined."
			)
		except Exception:
			pass

		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": "Payment verification failed. Invalid Razorpay signature.",
		}

	now_str = now_datetime().strftime("%Y-%m-%d %H:%M:%S")

	cache = frappe.cache()
	cached_item = get_cached_record(cache, f"{STALL_CACHE_PREFIX}{reg_id}")
	if cached_item:
		cached_item["payment_status"] = "Paid"
		cached_item["status"] = "Confirmed"
		cached_item["razorpay_order_id"] = order_id
		cached_item["razorpay_payment_id"] = payment_id
		cached_item["razorpay_signature"] = signature
		cached_item["payment_date"] = now_str
		set_cached_record(cache, f"{STALL_CACHE_PREFIX}{reg_id}", cached_item)

	if frappe.db.exists("ConnectFest Registration", {"registration_id": reg_id}):
		p_code = frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "pass_code")
		if not p_code or p_code.startswith("CF-2611-"):
			from connectfest.services.common import generate_secure_pass_code
			p_code = generate_secure_pass_code("CF")
		st_num = frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "stall_number") or ""
		em = frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "email") or ""
		qr_pl = p_code
		p2_name = (frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "pass_2_name") or "").strip()
		p2_code = (frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "pass_2_pass_code") or "").strip()
		if p2_name and (not p2_code or p2_code.startswith("CF-2611-") or p2_code.endswith("-P2")):
			from connectfest.services.common import generate_secure_pass_code
			p2_code = generate_secure_pass_code("CF")
		p2_em = (frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "pass_2_email") or "").strip()
		p2_qr = p2_code if (p2_name and p2_code) else ""
		frappe.db.set_value(
			"ConnectFest Registration",
			{"registration_id": reg_id},
			{
				"payment_status": "Paid",
				"payment_mode": "Online",
				"status": "Confirmed",
				"razorpay_order_id": order_id,
				"razorpay_payment_id": payment_id,
				"razorpay_signature": signature,
				"payment_date": now_str,
				"pass_code": p_code,
				"qr_payload": qr_pl,
				"pass_2_pass_code": p2_code if p2_name else "",
				"pass_2_qr_payload": p2_qr if p2_name else "",
			},
		)
		frappe.db.commit()
	elif cached_item:
		try:
			doc = frappe.get_doc({"doctype": "ConnectFest Registration", **cached_item})
			doc.flags.ignore_permissions = True
			doc.insert(ignore_if_duplicate=True)
			frappe.db.commit()
		except Exception:
			pass

	# Atomically update ConnectFest Stall status to Booked
	stall_num = safe_str((cached_item.get("stall_number") if cached_item else None) or data.get("stall_number") or data.get("stall_numbers") or data.get("stall_no"))
	if not stall_num and frappe.db.exists("ConnectFest Registration", {"registration_id": reg_id}):
		stall_num = frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "stall_number")

	if not stall_num:
		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": "Payment cannot be completed without a mandatory stall_number. Please select which stall you are purchasing."
		}

	if stall_num and frappe.db.exists("ConnectFest Stall", stall_num):
		stall_doc = frappe.get_doc("ConnectFest Stall", stall_num)

		# Check for Late Payment Conflict (Hold expired and stall was taken/blocked during delay):
		is_booked_by_other = (stall_doc.status == "Booked" and stall_doc.booked_by_registration and stall_doc.booked_by_registration != reg_id)
		is_blocked = bool(stall_doc.is_blocked_by_admin or stall_doc.status == "Blocked")

		if is_booked_by_other or is_blocked:
			conflict_reason = f"Stall {stall_num} was reserved by administration" if is_blocked else f"Stall {stall_num} was booked by another exhibitor ({stall_doc.booked_by_name or stall_doc.booked_by_registration}) after hold expiration"

			# 1. Update Registration status as Conflict
			frappe.db.set_value(
				"ConnectFest Registration",
				{"registration_id": reg_id},
				{
					"payment_status": "Paid - Conflict",
					"status": "Pending Reallocation / Refund",
					"stall_number": None,
				}
			)
			frappe.db.commit()

			# 2. Trigger Razorpay Automatic Refund
			refund_id = None
			refund_success = False
			paid_amount_rupees = flt(frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "amount"))
			amount_in_paise = int(paid_amount_rupees * 100) if paid_amount_rupees else None

			if not cfg["mock_mode"] and payment_id:
				if not razorpay:
					frappe.log_error("Razorpay Auto Refund Error", "Python package 'razorpay' is not installed.")
				else:
					try:
						client = razorpay.Client(auth=(cfg["key_id"], cfg["key_secret"]))
						ref_payload = {
							"notes": {
								"reason": conflict_reason,
								"registration_id": reg_id,
								"stall_number": stall_num,
							}
						}
						if amount_in_paise:
							ref_payload["amount"] = amount_in_paise
						ref_resp = client.payment.refund(payment_id, ref_payload)
						refund_id = ref_resp.get("id")
						refund_success = True
					except Exception as ref_err:
						frappe.log_error("Razorpay Auto Refund Error", str(ref_err))
			else:
				refund_id = f"rfnd_mock_{int(time.time())}"
				refund_success = True

			if refund_success:
				frappe.db.set_value(
					"ConnectFest Registration",
					{"registration_id": reg_id},
					{
						"payment_status": "Refunded",
						"status": "Refunded (Stall Conflict)",
					}
				)
				frappe.db.commit()

			try:
				from connectfest.services.notifications import send_payment_failure_email
				send_payment_failure_email(
					registration_id=reg_id,
					stall_number=stall_num,
					error_message=f"Stall is no longer available ({conflict_reason}). Payment refund initiated."
				)
			except Exception:
				pass

			frappe.local.response["http_status_code"] = 409
			return {
				"status": "conflict_refunded" if refund_success else "conflict_pending_admin",
				"message": f"Stall {stall_num} is no longer available ({conflict_reason}). " + (f"Your payment of ₹{paid_amount_rupees:,.2f} has been automatically refunded (Refund ID: {refund_id})." if refund_success else "Our event desk will reallocate another stall of the same tier or process a 100% refund."),
				"registration_id": reg_id,
				"requested_stall": stall_num,
				"conflict_reason": conflict_reason,
				"refund_initiated": refund_success,
				"refund_id": refund_id,
				"razorpay_payment_id": payment_id,
			}

		fn = (cached_item.get("full_name") if cached_item else "") or frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "full_name") or frappe.db.get_value("ConnectFest Registration", reg_id, "full_name")
		cp = (cached_item.get("company_name") if cached_item else "") or frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "company_name") or frappe.db.get_value("ConnectFest Registration", reg_id, "company_name")
		em = (cached_item.get("email") if cached_item else "") or frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "email") or frappe.db.get_value("ConnectFest Registration", reg_id, "email")
		mb = (cached_item.get("mobile_no") if cached_item else "") or frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "mobile_no") or frappe.db.get_value("ConnectFest Registration", reg_id, "mobile_no")

		if not fn or "@" in str(fn):
			cand = frappe.db.get_value("ConnectFest Registration", {"email": em}, "full_name") if em else None
			if cand and "@" not in str(cand):
				fn = cand
			elif em:
				cand = frappe.db.get_value("User", em, "full_name")
				if cand and "@" not in str(cand):
					fn = cand
				else:
					fn = em.split("@")[0].replace(".", " ").replace("_", " ").title()
			else:
				fn = "Exhibitor"

		stall_update_fields = {
			"status": "Booked",
			"is_blocked_by_admin": 0,
			"booked_by_registration": reg_id,
			"booked_by_name": fn,
			"booked_by_company": cp,
			"booked_by_email": em,
			"booked_by_mobile": mb,
			"hold_token": "",
			"hold_expires_at": None,
		}
		if frappe.db.has_column("ConnectFest Stall", "payment_mode"):
			stall_update_fields["payment_mode"] = "Online"

		frappe.db.set_value(
			"ConnectFest Stall",
			stall_num,
			stall_update_fields,
			update_modified=True,
		)
		frappe.db.commit()
		from connectfest.services.stalls import invalidate_stalls_cache
		invalidate_stalls_cache()
		from connectfest.services.common import STALL_LOCK_PREFIX
		try:
			cache.delete(cache.make_key(f"{STALL_LOCK_PREFIX}{stall_num}"))
		except Exception:
			pass
		try:
			from connectfest.services.realtime import broadcast_stall_update
			broadcast_stall_update(
				stall_num,
				"Booked",
				{
					"booked_by_registration": reg_id,
					"booked_by_name": fn,
					"booked_by_company": cp,
				}
			)
		except Exception:
			pass

	# Trigger Booking Confirmation Email & WhatsApp asynchronously
	site_name = getattr(getattr(frappe, "local", None), "site", "connectfest.localhost") or "connectfest.localhost"
	try:
		_notification_executor.submit(
			_dispatch_confirmation_notifications,
			site_name,
			reg_id,
			stall_num,
			"Online",
			payment_id,
			now_str,
		)
	except Exception:
		try:
			from connectfest.services.notifications import send_booking_confirmation_email
			send_booking_confirmation_email(
				registration_id=reg_id,
				stall_numbers=stall_num,
				payment_mode="Online",
				razorpay_payment_id=payment_id,
				payment_date=now_str
			)
		except Exception:
			pass

	if hasattr(frappe.local, "message_log"):
		frappe.local.message_log = [m for m in getattr(frappe.local, "message_log", []) if "Email Account" not in str(m)]
	if hasattr(frappe, "response") and isinstance(frappe.response, dict) and "_server_messages" in frappe.response:
		del frappe.response["_server_messages"]

	# Generate official Exhibitor Badge Pass upon confirmed payment
	exhibitor_pass_url = ""
	p2_pass_url = ""
	try:
		from connectfest.services.exhibitor_badge import generate_exhibitor_badge_image
		rec = frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "*", as_dict=True) or cached_item
		if rec:
			exhibitor_pass_url = generate_exhibitor_badge_image(rec, pass_index=1)
			if exhibitor_pass_url and frappe.db.has_column("ConnectFest Registration", "exhibitor_pass_url"):
				frappe.db.set_value("ConnectFest Registration", {"registration_id": reg_id}, "exhibitor_pass_url", exhibitor_pass_url)
			if rec.get("pass_2_name"):
				p2_pass_url = generate_exhibitor_badge_image(rec, pass_index=2)
				if p2_pass_url and frappe.db.has_column("ConnectFest Registration", "pass_2_pass_url"):
					frappe.db.set_value("ConnectFest Registration", {"registration_id": reg_id}, "pass_2_pass_url", p2_pass_url)
			frappe.db.commit()
	except Exception:
		pass

	res_data = {
		"status": "success",
		"message": "Payment verified successfully! Stall registration is confirmed.",
		"registration_id": reg_id,
		"stall_number": stall_num,
		"pass_code": p_code,
		"payment_status": "Paid",
		"booking_status": "Confirmed",
		"razorpay_order_id": order_id,
		"razorpay_payment_id": payment_id,
		"payment_date": now_str,
	}
	return res_data


@handle_api_errors("ConnectFest Payment Preview Error")
def preview_payment(**kwargs):
	"""
	Nuqid-style Preview Payment API.
	Calculates and previews the payable breakdown before checkout.
	Stall Number is STRICTLY MANDATORY!
	"""
	data = extract_request_data(kwargs)
	is_internal = bool(kwargs.get("is_internal") or kwargs.get("skip_auth"))
	docname = safe_str(data.get("reference_docname") or data.get("registration_id") or data.get("docname"))
	doctype = safe_str(data.get("reference_doctype") or data.get("doctype"), "ConnectFest Registration")
	stall_num = safe_str(data.get("stall_number") or data.get("stall_numbers") or data.get("stall_no") or kwargs.get("stall_number"))

	from connectfest.services.auth import get_authenticated_user
	sess_user = get_authenticated_user(data, **kwargs) or getattr(frappe.session, "user", None)
	if not sess_user or sess_user == "Guest":
		candidate_email = (data.get("email") or data.get("user_email") or "").strip().lower()
		candidate_mob = (data.get("mobile_no") or data.get("phone") or "").strip()
		if not candidate_email and candidate_mob:
			candidate_email = (
				frappe.db.get_value("ConnectFest Registration", {"mobile_no": candidate_mob}, "email")
				or frappe.db.get_value("User", {"mobile_no": candidate_mob}, "name")
			)
		if not candidate_email and docname:
			candidate_email = (
				frappe.db.get_value("ConnectFest Registration", {"registration_id": docname}, "email")
				or frappe.db.get_value("ConnectFest Registration", docname, "email")
			)
		if not candidate_email and stall_num and frappe.db.exists("ConnectFest Stall", stall_num):
			stall_holder_email = frappe.db.get_value("ConnectFest Stall", stall_num, "booked_by_email")
			if stall_holder_email:
				candidate_email = stall_holder_email

		if candidate_email:
			sess_user = candidate_email
			try:
				frappe.set_user(sess_user)
			except Exception:
				pass

	# Auto-resolve reference_docname / registration_id for logged-in exhibitor if not explicitly provided
	if not docname and sess_user and sess_user != "Guest":
		if stall_num:
			docname = (
				frappe.db.get_value("ConnectFest Registration", {"email": sess_user, "stall_number": stall_num, "payment_status": ("!=", "Paid")}, "registration_id")
				or frappe.db.get_value("ConnectFest Registration", {"email": sess_user, "stall_number": stall_num}, "registration_id")
				or frappe.db.get_value("ConnectFest Registration", {"email": sess_user, "stall_number": stall_num}, "name")
			)
		if not docname:
			docname = (
				frappe.db.get_value("ConnectFest Registration", {"email": sess_user, "payment_status": ("!=", "Paid")}, "registration_id", order_by="creation desc")
				or frappe.db.get_value("ConnectFest Registration", {"email": sess_user}, "registration_id", order_by="creation desc")
				or frappe.db.get_value("ConnectFest Registration", {"email": sess_user}, "name", order_by="creation desc")
			)

	if not docname and stall_num and frappe.db.exists("ConnectFest Stall", stall_num):
		stall_reg = frappe.db.get_value("ConnectFest Stall", stall_num, "booked_by_registration")
		if stall_reg:
			docname = stall_reg

	if not is_internal and not docname and (not sess_user or sess_user == "Guest"):
		frappe.local.response["http_status_code"] = 401
		return {
			"status": "unauthorized",
			"message": "Login required to preview stall payment. Please log in with your registered mobile or email via OTP.",
		}

	# Check visitor restriction
	if (docname and str(docname).startswith("VIS-")) or frappe.db.exists("ConnectFest Visitor Registration", {"registration_id": docname}) or frappe.db.exists("ConnectFest Visitor Registration", docname):
		frappe.local.response["http_status_code"] = 403
		return {
			"status": "forbidden",
			"message": "Visitors are registered for Free Entry passes only and cannot select or purchase exhibitor stalls. To book a stall, please register as an Exhibitor.",
		}

	if not docname:
		if frappe.db.exists("ConnectFest Visitor Registration", {"email": sess_user}):
			frappe.local.response["http_status_code"] = 403
			return {
				"status": "forbidden",
				"message": "Visitors are registered for Free Entry passes only and cannot select or purchase exhibitor stalls. To book a stall, please register as an Exhibitor.",
			}
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "reference_docname or registration_id is required"}

	cache = frappe.cache()
	record = get_cached_record(cache, f"{STALL_CACHE_PREFIX}{docname}")
	if not record and frappe.db.exists("ConnectFest Registration", {"registration_id": docname}):
		records = frappe.get_all("ConnectFest Registration", filters={"registration_id": docname}, fields=["*"], limit=1)
		if records:
			record = records[0]

	if not record:
		frappe.local.response["http_status_code"] = 404
		return {"status": "error", "message": f"Record '{docname}' not found for preview"}

	# Block payment preview if already Paid & Confirmed
	db_payment_status = record.get("payment_status") or frappe.db.get_value("ConnectFest Registration", {"registration_id": docname}, "payment_status")
	if db_payment_status == "Paid":
		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": f"This registration '{docname}' has already been paid and confirmed (Stall: {record.get('stall_number')}). Multiple payments are strictly prohibited!",
			"payment_status": "Paid",
			"stall_number": record.get("stall_number"),
		}

	# IDOR Prevention: Ensure logged-in user owns this registration (unless Admin)
	from connectfest.services.auth import is_admin_user
	is_admin = is_admin_user(sess_user) if (sess_user and sess_user != "Guest") else False
	if not is_internal and sess_user and sess_user != "Guest" and not is_admin:
		rec_email = (record.get("email") or "").strip().lower()
		rec_mob = (record.get("mobile_no") or "").strip()
		sess_lower = sess_user.strip().lower()
		user_phone = (frappe.db.get_value("User", sess_user, "phone") or frappe.db.get_value("User", sess_user, "mobile_no") or "").strip()
		if rec_email != sess_lower and (not user_phone or user_phone != rec_mob):
			frappe.local.response["http_status_code"] = 403
			return {
				"status": "forbidden",
				"message": "Access Denied: You cannot preview payments for another attendee's registration."
			}

	stall_num = safe_str(data.get("stall_number") or data.get("stall_numbers") or data.get("stall_no") or record.get("stall_number"))
	if not stall_num:
		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": "Stall Number (stall_number) is mandatory for payment preview! Please select which stall you want to buy (e.g. PR-05, ST-12, SL-01)."
		}

	if not frappe.db.exists("ConnectFest Stall", stall_num):
		frappe.local.response["http_status_code"] = 404
		return {"status": "error", "message": f"Stall '{stall_num}' does not exist in ConnectFest inventory"}

	stall_doc = frappe.get_doc("ConnectFest Stall", stall_num)

	# Strict CNR check when admin restriction is enabled or for corner stalls
	from connectfest.services.bni_members import is_valid_bni_member, is_crn_bni_restriction_enabled
	should_check_cnr = (is_crn_bni_restriction_enabled() or cint(getattr(stall_doc, "crn", 0)) == 1)
	if should_check_cnr and not is_internal and not is_admin:
		u_mob = (
			record.get("mobile_no")
			or (frappe.db.get_value("User", sess_user, "mobile_no") if sess_user and sess_user != "Guest" else None)
			or (frappe.db.get_value("User", sess_user, "phone") if sess_user and sess_user != "Guest" else None)
			or data.get("mobile_no")
			or data.get("phone")
		)
		u_email = (
			record.get("email")
			or (sess_user if sess_user and sess_user != "Guest" else None)
			or data.get("email")
		)
		u_name = (
			record.get("full_name")
			or (frappe.db.get_value("User", sess_user, "full_name") if sess_user and sess_user != "Guest" else None)
			or data.get("full_name")
			or data.get("name")
		)
		reg_bni = cint(record.get("is_cnr_member", 0)) or cint(record.get("is_bni_member", 0))
		is_bni, bni_doc = is_valid_bni_member(mobile_no=u_mob, email=u_email, name=u_name)
		if reg_bni == 1:
			is_bni = True
		target_reg = record.get("name") or locals().get("docname") or locals().get("reg_id")
		if is_bni and target_reg and cint(record.get("is_bni_member")) != 1:
			frappe.db.set_value("ConnectFest Registration", target_reg, "is_bni_member", 1, update_modified=False)
			frappe.db.set_value("ConnectFest Registration", target_reg, "is_cnr_member", 1, update_modified=False)
		elif not is_bni and target_reg and not reg_bni:
			frappe.db.set_value("ConnectFest Registration", target_reg, "is_bni_member", 0, update_modified=False)
			frappe.db.set_value("ConnectFest Registration", target_reg, "is_cnr_member", 0, update_modified=False)

		if not is_bni:
			frappe.local.response["http_status_code"] = 400
			return {
				"status": "error",
				"message": "Payment is strictly restricted to verified CNR (Chennai North Region) members",
			}

	is_valid_hold, hold_err = validate_stall_hold_for_user(
		stall_doc,
		reg_id=docname,
		user_email=record.get("email"),
		user_mobile=record.get("mobile_no"),
		sess_user=sess_user
	)
	if not is_valid_hold:
		frappe.local.response["http_status_code"] = hold_err.get("http_status_code", 400)
		return {"status": hold_err.get("status", "error"), "message": hold_err.get("message")}

	category = stall_doc.tier
	from connectfest.services.pricing import get_tier_details
	from connectfest.services.bni_members import calculate_stall_price_for_user

	tier_info = get_tier_details(category)
	user_mob = record.get("mobile_no") or data.get("mobile_no")
	user_email = record.get("email") or sess_user
	is_bni_flag = record.get("is_bni_member")

	eff_price = flt(stall_doc.price) if flt(stall_doc.price) > 0 else tier_info["price"]
	pricing = calculate_stall_price_for_user(
		tier=category,
		user_mobile=user_mob,
		user_email=user_email,
		is_bni_member=is_bni_flag,
		custom_base_price=eff_price
	)
	base_amount = pricing["base_amount"]
	gst_pct = pricing["gst_percent"]
	tax_amount = pricing["tax_amount"]
	total_amount = pricing["total_amount"]

	record["stall_number"] = stall_num
	record["stall_category"] = category
	record["amount"] = total_amount
	record["base_amount"] = base_amount
	record["tax_amount"] = tax_amount
	record["gst_percent"] = gst_pct
	record["is_bni_member"] = pricing["is_bni_member"]
	record["non_bni_extra_percentage"] = pricing["non_bni_extra_percentage"]
	record["surcharge_amount"] = pricing["surcharge_amount"]
	set_cached_record(cache, f"{STALL_CACHE_PREFIX}{docname}", record)

	expires_in = 600
	if stall_doc.hold_expires_at:
		remaining = int((stall_doc.hold_expires_at - now_datetime()).total_seconds())
		expires_in = max(0, remaining)

	if hasattr(frappe.local, "message_log"):
		frappe.local.message_log = [m for m in getattr(frappe.local, "message_log", []) if "Email Account" not in str(m)]
	if hasattr(frappe, "response") and isinstance(frappe.response, dict) and "_server_messages" in frappe.response:
		del frappe.response["_server_messages"]

	pricing_payload = {
		"base_amount": base_amount,
		"original_tier_price": pricing["original_price"],
		"is_bni_member": pricing["is_bni_member"],
		"non_bni_extra_percentage": pricing["non_bni_extra_percentage"],
		"surcharge_amount": pricing["surcharge_amount"],
		"gst_percent": gst_pct,
		"tax_amount": tax_amount,
		"total_amount": total_amount,
		"currency": "INR",
		"amount_in_paise": int(total_amount * 100),
	}

	from connectfest.services.referrals import check_referral_code_eligibility, extract_referral_code_from_data
	ref_code = extract_referral_code_from_data(data, kwargs)
	extra_preview_fields = {}
	if ref_code:
		is_ref_ok, clean_ref_code, ref_err = check_referral_code_eligibility(
			ref_code,
			user_email=user_email,
			user_mobile=user_mob,
			exclude_reg_id=docname,
		)
		if not is_ref_ok:
			return ref_err
		pricing_payload.update({
			"original_total_amount": total_amount,
			"discount_amount": total_amount,
			"discount_percent": 100.0,
			"total_amount": 0.0,
			"amount_in_paise": 0,
			"is_free": True,
			"referral_code": clean_ref_code,
		})
		extra_preview_fields = {
			"is_free": True,
			"referral_code": clean_ref_code,
			"discount_percent": 100.0,
		}

	return {
		"status": "success",
		"message": f"Payment preview generated for stall {stall_num}",
		"reference_doctype": doctype,
		"reference_docname": docname,
		"stall_number": stall_num,
		"stall_category": category,
		"dimensions": stall_doc.dimensions,
		**extra_preview_fields,
		"hold_status": {
			"is_held_by_you": True,
			"hold_expires_at": str(stall_doc.hold_expires_at) if stall_doc.hold_expires_at else None,
			"expires_in_seconds": expires_in,
		},
		"item_details": {
			"stall_number": stall_num,
			"stall_category": category,
			"dimensions": stall_doc.dimensions,
			"description": tier_info.get("description", ""),
			"gst_percent": gst_pct,
			"company_name": record.get("company_name"),
			"full_name": record.get("full_name"),
			"email": record.get("email"),
			"mobile_no": record.get("mobile_no"),
		},
		"pricing": pricing_payload,
		"payment_status": record.get("payment_status", "Pending"),
	}


@handle_api_errors("ConnectFest Checkout Error")
def checkout(**kwargs):
	"""
	Nuqid-style Checkout API.
	Creates Razorpay order with test/live keys and returns payload for Razorpay Checkout popup.
	"""
	data = extract_request_data(kwargs)
	docname = safe_str(data.get("reference_docname") or data.get("registration_id") or data.get("docname"))
	doctype = safe_str(data.get("reference_doctype") or data.get("doctype"), "ConnectFest Registration")
	gateway = safe_str(data.get("payment_gateway"), "Razorpay")

	if not docname:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "reference_docname or registration_id is required"}

	order_kwargs = {k: v for k, v in kwargs.items() if k not in ("registration_id", "is_internal")}
	order_res = create_razorpay_order(registration_id=docname, is_internal=True, **order_kwargs)
	if order_res.get("status") in ("error", "unauthorized", "forbidden") or order_res.get("action") == "booked_via_referral":
		return order_res

	order_info = order_res.get("order", {})
	customer = order_res.get("customer", {})

	return {
		"status": "success",
		"message": f"Checkout initiated successfully for stall {order_info.get('stall_number')}",
		"payment_gateway": gateway,
		"reference_doctype": doctype,
		"reference_docname": docname,
		"stall_number": order_info.get("stall_number"),
		"stall_category": order_info.get("stall_category"),
		"dimensions": order_info.get("dimensions"),
		"razorpay_order_id": order_info.get("id"),
		"order_id": order_info.get("id"),
		"key_id": order_info.get("key_id"),
		"amount": order_info.get("amount"),
		"amount_in_rupees": order_info.get("amount_in_rupees"),
		"currency": order_info.get("currency", "INR"),
		"mock_mode": order_info.get("mock_mode", False),
		"customer": customer,
	}


@handle_api_errors("ConnectFest Finalize Payment Error")
def finalize_payment(**kwargs):
	"""
	Nuqid-style Finalize Payment API.
	Verifies Razorpay HMAC signature and marks order as Paid & Confirmed.
	"""
	data = extract_request_data(kwargs)
	docname = safe_str(data.get("reference_docname") or data.get("registration_id") or data.get("docname"))
	kwargs["registration_id"] = docname

	verify_res = verify_razorpay_payment(**kwargs)
	if verify_res.get("status") in ("error", "unauthorized", "forbidden", "conflict_refunded", "conflict_pending_admin"):
		return verify_res

	res_fin = {
		"status": "success",
		"message": f"Payment finalized successfully for stall {verify_res.get('stall_number')}! Registration confirmed.",
		"reference_doctype": data.get("reference_doctype") or "ConnectFest Registration",
		"reference_docname": docname,
		"registration_id": docname,
		"stall_number": verify_res.get("stall_number"),
		"pass_code": verify_res.get("pass_code"),
		"payment_status": "Paid",
		"booking_status": "Confirmed",
		"razorpay_order_id": data.get("razorpay_order_id"),
		"razorpay_payment_id": data.get("razorpay_payment_id"),
		"payment_date": verify_res.get("payment_date"),
	}
	return res_fin


@handle_api_errors("ConnectFest Admin Confirm Payment Error")
def admin_confirm_payment(**kwargs):
	"""
	Admin API: Process & record payment (Cash or Online) directly for an exhibitor.
	Only Event Administrators can accept and record Cash payments.
	Allocates and confirms stall booking, updates payment status to Paid, and sends confirmation email.
	"""
	from connectfest.services.auth import check_admin_permission
	err = check_admin_permission("record payment")
	if err:
		return err

	data = extract_request_data(kwargs)
	reg_id = safe_str(data.get("registration_id") or data.get("reg_id"))
	mobile_no = safe_str(data.get("mobile_no") or data.get("phone") or data.get("mobile"))
	email = safe_str(data.get("email") or data.get("user_email")).lower()
	full_name = safe_str(data.get("full_name") or data.get("name"))
	company_name = safe_str(data.get("company_name") or data.get("company"))
	raw_logo = safe_str(data.get("company_logo") or data.get("logo"))
	company_logo = ""
	if raw_logo:
		from connectfest.services.common import save_image_from_base64_or_url
		company_logo = save_image_from_base64_or_url(raw_logo, file_name_prefix=f"logo_{mobile_no[-4:] if len(mobile_no)>=4 else 'stall'}")

	location = safe_str(data.get("location"))
	industry = safe_str(data.get("industry"))
	segment = safe_str(data.get("segment"))
	is_bni_member = parse_boolean(data.get("is_bni_member", 0))
	region_name = safe_str(data.get("region_name"))
	chapter_name = safe_str(data.get("chapter_name"))
	if is_bni_member:
		region_name = region_name or "Chennai"
		chapter_name = chapter_name or "Connect Chapter"
	else:
		region_name = ""
		chapter_name = ""
	raw_source = safe_str(data.get("source_of_info") or data.get("source"), "Other")
	valid_sources = ["Social Media", "BNI Chapter", "Friends / Family", "WhatsApp", "Email Campaign", "Website", "Word of Mouth", "Other"]
	source_of_info = raw_source if raw_source in valid_sources else "Other"
	raw_stall = data.get("stall_number") or data.get("stall_numbers") or data.get("stall_no") or data.get("stalls") or kwargs.get("stall_number") or kwargs.get("stall_numbers")
	stall_list = parse_stall_numbers(raw_stall)
	if parse_boolean(data.get("unblock", 0)) or safe_str(data.get("action")).lower() == "unblock" or safe_str(data.get("booking_type")).lower() == "unblock":
		from connectfest.services.stalls import toggle_stall_block
		if not stall_list:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "Stall Number (stall_number) is mandatory to unblock."}
		results = [toggle_stall_block(stall_number=st, action="unblock") for st in stall_list]
		return results[0] if len(results) == 1 else {"status": "success", "action": "unblocked", "results": results}

	if len(stall_list) > 1:
		from connectfest.services.stalls import admin_book_stall
		if (
			"payment_mode" not in kwargs
			and not data.get("payment_mode")
			and not parse_boolean(data.get("block", 0))
			and not data.get("booking_type")
			and not data.get("action")
			and not parse_boolean(data.get("create_order", 0))
		):
			kwargs["payment_mode"] = "Cash"
		frappe.flags._in_admin_confirm_payment = True
		frappe.flags._in_admin_stall_booking = True
		try:
			return admin_book_stall(**kwargs)
		finally:
			frappe.flags._in_admin_confirm_payment = False
			frappe.flags._in_admin_stall_booking = False
	stall_num = stall_list[0] if stall_list else ""
	action = safe_str(data.get("action")).lower()
	create_order = parse_boolean(data.get("create_order", 0)) or action == "create_order"
	is_block = (
		parse_boolean(data.get("block", 0))
		or safe_str(data.get("payment_mode")).lower() == "block"
		or action == "block"
		or safe_str(data.get("booking_type")).lower() == "block"
	)
	raw_pay_mode = safe_str(data.get("payment_mode"))
	utr_number = safe_str(data.get("utr_number") or data.get("utr"))
	receipt_no = safe_str(data.get("receipt_no") or data.get("reference_id") or data.get("transaction_id") or utr_number)
	rzp_payment_id = safe_str(data.get("razorpay_payment_id") or data.get("payment_id"))
	if not utr_number:
		utr_number = rzp_payment_id or receipt_no
	raw_image = safe_str(data.get("image") or data.get("payment_image") or data.get("screenshot") or data.get("proof_image"))
	saved_image = ""
	if raw_image or (getattr(frappe, "request", None) and getattr(frappe.request, "files", None)):
		from connectfest.services.common import save_image_from_base64_or_url
		saved_image = save_image_from_base64_or_url(raw_image, file_name_prefix=f"cnr_{mobile_no[-4:] if len(mobile_no)>=4 else 'stall'}")
	remarks = safe_str(data.get("remarks") or data.get("notes"))

	if is_block:
		payment_mode = "Block"
	elif not raw_pay_mode:
		payment_mode = "Online" if create_order else "Cash"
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

	from connectfest.services.common import STALL_LOCK_PREFIX

	# Validate Stall Number existence
	if not stall_num:
		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": "Stall Number (stall_number) is mandatory! Please specify which stall is being booked."
		}

	if not frappe.db.exists("ConnectFest Stall", stall_num):
		frappe.local.response["http_status_code"] = 404
		return {
			"status": "error",
			"message": f"Stall '{stall_num}' does not exist in ConnectFest inventory!"
		}

	stall_doc = frappe.get_doc("ConnectFest Stall", stall_num)
	chosen_stall = stall_num

	force = parse_boolean(data.get("force", 0)) or parse_boolean(data.get("allow_reassign", 0))
	allow_existing = parse_boolean(data.get("allow_existing", 0)) or parse_boolean(data.get("confirm_existing", 0))
	allow_new = parse_boolean(data.get("allow_new", 0)) or parse_boolean(data.get("allow_multiple", 0)) or parse_boolean(data.get("multi_stall", 0))

	# Check whether caller explicitly requested new exhibitor registration or existing user payment
	register_param = data.get("register_user")
	if register_param is None:
		register_param = data.get("is_new_user")
	if register_param is None:
		register_param = data.get("new_registration")
	if register_param is None:
		register_param = data.get("is_new_registration")

	if register_param is not None:
		is_new_registration = parse_boolean(register_param)
	else:
		# Auto-detection: If caller provided full name AND (company_name or email) without register_user param,
		# treat as new user walk-in registration at the counter desk!
		is_new_registration = bool(full_name and (company_name or email))

	# Early Check 1: If stall is already booked, error out BEFORE touching users or registrations!
	if stall_doc.status == "Booked" and not force:
		booked_reg = stall_doc.booked_by_registration
		if reg_id and booked_reg and (booked_reg == reg_id):
			reg_pay = frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "payment_status")
			if reg_pay == "Paid":
				frappe.local.response["http_status_code"] = 409
				return {
					"status": "error",
					"error_type": "already_booked",
					"message": f"Stall '{chosen_stall}' is already booked and paid for this registration ({reg_id})!",
					"details": {
						"stall_number": chosen_stall,
						"registration_id": reg_id,
						"booked_by_name": stall_doc.booked_by_name,
						"booked_by_company": stall_doc.booked_by_company,
						"booked_by_email": stall_doc.booked_by_email,
						"booked_by_mobile": stall_doc.booked_by_mobile,
						"payment_status": "Paid",
						"payment_mode": getattr(stall_doc, "payment_mode", None) or "Paid",
					}
				}
		else:
			frappe.local.response["http_status_code"] = 409
			booked_by = stall_doc.booked_by_name or stall_doc.booked_by_company or stall_doc.booked_by_registration or "another exhibitor"
			return {
				"status": "error",
				"error_type": "already_booked",
				"message": f"Stall '{chosen_stall}' is already booked.",
				"details": {
					"stall_number": chosen_stall,
					"status": "Booked",
					"booked_by_registration": stall_doc.booked_by_registration,
					"booked_by_name": stall_doc.booked_by_name,
					"booked_by_company": stall_doc.booked_by_company,
					"booked_by_email": stall_doc.booked_by_email,
					"booked_by_mobile": stall_doc.booked_by_mobile,
					"payment_mode": getattr(stall_doc, "payment_mode", None) or "Paid",
				}
			}

	# Early Check 1B: If stall is already Blocked against a user, prevent blocking/booking by another user
	if stall_doc.status == "Blocked" and not force:
		blocked_mob = (getattr(stall_doc, "booked_by_mobile", None) or "").strip()
		blocked_email = (getattr(stall_doc, "booked_by_email", None) or "").strip().lower()
		blocked_reg = (getattr(stall_doc, "booked_by_registration", None) or "").strip()
		is_same_blocked_user = bool(
			(reg_id and blocked_reg and reg_id == blocked_reg)
			or (mobile_no and blocked_mob and mobile_no.strip() == blocked_mob)
			or (email and blocked_email and email.strip().lower() == blocked_email)
		)
		if is_block or not is_same_blocked_user:
			frappe.local.response["http_status_code"] = 409
			return {
				"status": "error",
				"error_type": "already_blocked",
				"message": f"Stall '{chosen_stall}' is already blocked for {stall_doc.booked_by_name or blocked_mob or blocked_email or 'another user'}.",
				"details": {
					"stall_number": chosen_stall,
					"status": "Blocked",
					"blocked_reason": getattr(stall_doc, "blocked_reason", None) or "",
					"booked_by_registration": blocked_reg,
					"booked_by_name": stall_doc.booked_by_name,
					"booked_by_company": stall_doc.booked_by_company,
					"booked_by_email": blocked_email,
					"booked_by_mobile": blocked_mob,
				}
			}

	# Early Check 2: BookMyShow-Style Active Hold Protection
	from connectfest.services.stalls import check_stall_hold_in_redis
	hold_info = check_stall_hold_in_redis(chosen_stall, stall_doc)
	if hold_info.get("is_held") and not force:
		held_data = hold_info.get("data") or {}
		held_reg = held_data.get("registration") or getattr(stall_doc, "booked_by_registration", None)
		held_email = held_data.get("email") or getattr(stall_doc, "booked_by_email", None)
		held_mobile = held_data.get("mobile") or getattr(stall_doc, "booked_by_mobile", None)
		held_name = held_data.get("name") or getattr(stall_doc, "booked_by_name", None) or "Another attendee"
		held_comp = held_data.get("company") or getattr(stall_doc, "booked_by_company", None) or ""

		is_same_holder = False
		if reg_id and held_reg and (reg_id == held_reg):
			is_same_holder = True
		elif email and held_email and (email.strip().lower() == held_email.strip().lower()):
			is_same_holder = True
		elif mobile_no and held_mobile and (mobile_no.strip() == held_mobile.strip()):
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
				"message": f"Stall '{chosen_stall}' is currently on HOLD! Another attendee is in the middle of completing online payment ({time_str} remaining). Please wait until the 10-minute hold expires or select another stall.",
				"details": {
					"stall_number": chosen_stall,
					"status": "Hold",
					"remaining_seconds": rem_secs,
					"hold_expires_at": str(getattr(stall_doc, "hold_expires_at", "") or ""),
				}
			}

	# 1. Resolve registration doc
	reg_doc = None
	if reg_id:
		if frappe.db.exists("ConnectFest Registration", reg_id):
			reg_doc = frappe.get_doc("ConnectFest Registration", reg_id)
		elif frappe.db.exists("ConnectFest Registration", {"registration_id": reg_id}):
			reg_doc = frappe.get_doc("ConnectFest Registration", {"registration_id": reg_id})

		if reg_doc and reg_doc.stall_number == chosen_stall and reg_doc.payment_status == "Paid" and not force:
			frappe.local.response["http_status_code"] = 409
			return {
				"status": "error",
				"error_type": "already_booked",
				"message": f"Registration '{reg_id}' has already booked and paid for stall '{chosen_stall}'!",
				"details": {
					"registration_id": reg_doc.registration_id,
					"full_name": reg_doc.full_name,
					"company_name": reg_doc.company_name,
					"email": reg_doc.email,
					"mobile_no": reg_doc.mobile_no,
					"stall_number": chosen_stall,
					"payment_status": "Paid",
					"payment_mode": reg_doc.payment_mode,
					"payment_date": str(reg_doc.payment_date or ""),
				}
			}

	# 2. Look up by mobile_no or email
	if not reg_doc and (mobile_no or email):
		filters = {}
		if mobile_no:
			filters["mobile_no"] = mobile_no
		elif email:
			filters["email"] = email

		candidates = frappe.get_all(
			"ConnectFest Registration",
			filters=filters,
			fields=["name", "registration_id", "full_name", "company_name", "email", "mobile_no", "location", "industry", "segment", "is_bni_member", "region_name", "chapter_name", "stall_number", "payment_status", "payment_mode", "creation"],
			order_by="creation desc"
		)

		if candidates:
			# Check if user already booked THIS specific stall (Admin can book additional stalls for the same user)
			already_booked_this = [r for r in candidates if r.stall_number == chosen_stall and r.payment_status == "Paid"]
			if already_booked_this and not force:
				ab = already_booked_this[0]
				frappe.local.response["http_status_code"] = 409
				return {
					"status": "error",
					"error_type": "already_booked",
					"message": f"This exhibitor has already booked and confirmed stall '{chosen_stall}' (Registration ID: {ab.registration_id})!",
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

			# If caller explicitly or implicitly intends to register a NEW exhibitor, error if already registered!
			if is_new_registration and not allow_existing:
				ex = candidates[0]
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

			# Existing user payment flow (Online or Cash):
			# Pick pending/unbooked registration, or create an additional registration record for multi-stall
			unbooked = [r for r in candidates if not r.stall_number or r.stall_number == chosen_stall or r.payment_status != "Paid"]
			if unbooked:
				target = unbooked[0]
				reg_doc = frappe.get_doc("ConnectFest Registration", target.name)
				if not reg_doc.stall_number or reg_doc.stall_number != chosen_stall:
					reg_doc.stall_number = chosen_stall
			else:
				# All existing registrations for this exhibitor are already Paid for other stalls!
				# Multi-stall purchase: create an additional registration record for this new stall inheriting their exhibitor profile
				prev = candidates[0]
				from connectfest.services.common import generate_stall_id
				new_reg_id = generate_stall_id(frappe.cache())
				reg_doc = frappe.get_doc({
					"doctype": "ConnectFest Registration",
					"registration_id": new_reg_id,
					"full_name": prev.full_name,
					"company_name": prev.company_name,
					"company_logo": getattr(prev, "company_logo", "") or "",
					"mobile_no": prev.mobile_no,
					"email": prev.email,
					"location": prev.location or "Chennai",
					"industry": prev.industry or "-",
					"segment": prev.segment or "-",
					"is_bni_member": 1 if prev.is_bni_member else 0,
					"region_name": (prev.region_name or "Chennai") if prev.is_bni_member else "",
					"chapter_name": (prev.chapter_name or "Connect Chapter") if prev.is_bni_member else "",
					"source_of_info": getattr(prev, "source_of_info", "Other") or "Other",
					"stall_number": chosen_stall,
					"status": "Registered",
					"payment_status": "Pending",
				})
				reg_doc.insert(ignore_permissions=True)
				frappe.db.commit()

	# 3. If STILL not found, check tabUser or create brand new User & Registration!
	if not reg_doc:
		if not mobile_no and not email:
			frappe.local.response["http_status_code"] = 400
			return {
				"status": "error",
				"message": "Please provide mobile_no (or email/registration_id) along with stall_number to book a stall!"
			}

		clean_mob = mobile_no
		clean_email = email
		clean_name = full_name
		clean_comp = company_name

		# 3A. Prioritize ConnectFest CNR Member details if present for mobile_no or email
		from connectfest.services.stalls import _find_cnr_member_details
		cnr_info = _find_cnr_member_details(clean_mob, clean_email)
		if cnr_info:
			clean_name = full_name or cnr_info.get("full_name") or ""
			clean_email = email or cnr_info.get("email") or ""
			clean_mob = mobile_no or cnr_info.get("mobile_no") or ""
			clean_comp = company_name or cnr_info.get("company_name") or clean_name
			industry = industry or cnr_info.get("industry") or ""
			chapter_name = chapter_name or cnr_info.get("chapter_name") or "Connect Chapter"
			region_name = region_name or "Chennai"
			is_bni_member = True

		# 3B. Check if User exists by mobile or email (fallback if not in CNR Member)
		found_user = None
		if clean_mob:
			found_user = frappe.db.get_value("User", {"mobile_no": clean_mob}, ["name", "email", "full_name"], as_dict=True) or frappe.db.get_value("User", {"phone": clean_mob}, ["name", "email", "full_name"], as_dict=True)
		if not found_user and clean_email:
			found_user = frappe.db.get_value("User", {"email": clean_email}, ["name", "email", "full_name"], as_dict=True)

		if found_user:
			clean_email = clean_email or found_user.get("email")
			clean_name = clean_name or found_user.get("full_name")
			if is_new_registration and not allow_existing:
				frappe.local.response["http_status_code"] = 409
				return {
					"status": "error",
					"error_type": "already_registered",
					"message": "Already registered! A user with these contact details already exists.",
					"details": {
						"full_name": found_user.get("full_name"),
					}
				}

		# If caller is doing existing user payment, but user is not registered in User or CNR Member at all:
		if not is_new_registration and not found_user and not clean_name:
			frappe.local.response["http_status_code"] = 404
			return {
				"status": "error",
				"error_type": "user_not_found",
				"message": "Exhibitor not found. Please provide full name and company name."
			}

		clean_name = clean_name or (f"Exhibitor {clean_mob[-4:]}" if len(clean_mob) >= 4 else "Exhibitor")
		clean_comp = clean_comp or clean_name
		clean_email = clean_email or (f"exhibitor_{clean_mob}@connectfest.in" if clean_mob else "")

		if clean_email:
			from connectfest.services.auth import ensure_frappe_user
			ensure_frappe_user(clean_email, clean_name, clean_mob, role="Website User")

		from connectfest.services.common import generate_stall_id
		new_reg_id = generate_stall_id(frappe.cache())

		reg_doc = frappe.get_doc({
			"doctype": "ConnectFest Registration",
			"registration_id": new_reg_id,
			"full_name": clean_name,
			"company_name": clean_comp,
			"company_logo": company_logo,
			"mobile_no": clean_mob,
			"email": clean_email,
			"location": location or "Chennai",
			"industry": industry or "-",
			"segment": segment or "-",
			"is_bni_member": 1 if is_bni_member else 0,
			"region_name": region_name or "",
			"chapter_name": chapter_name or "",
			"source_of_info": source_of_info,
			"stall_number": chosen_stall,
			"status": "Registered",
			"payment_status": "Pending",
		})
		reg_doc.insert(ignore_permissions=True)
		frappe.db.commit()

	actual_reg_id = doc_reg_id = reg_doc.registration_id or reg_doc.name
	if getattr(reg_doc, "is_bni_member", 0):
		if not getattr(reg_doc, "region_name", None):
			reg_doc.region_name = region_name or "Chennai"
		if not getattr(reg_doc, "chapter_name", None):
			reg_doc.chapter_name = chapter_name or "Connect Chapter"

	# Already booked check: reject only if booked by ANOTHER exhibitor
	if stall_doc.status == "Booked" and stall_doc.booked_by_registration and stall_doc.booked_by_registration != actual_reg_id:
		frappe.local.response["http_status_code"] = 409
		return {
			"status": "error",
			"message": f"Stall '{chosen_stall}' is already booked by another exhibitor."
		}

	# IMPORTANT: If stall was blocked by admin, Admin is booking it now, so unblock it!
	if stall_doc.is_blocked_by_admin or stall_doc.status == "Blocked":
		stall_doc.is_blocked_by_admin = 0
		stall_doc.blocked_reason = None

	from connectfest.services.pricing import get_tier_pricing
	dynamic_prices = get_tier_pricing()
	tier = stall_doc.tier or "Regular"
	final_amount = dynamic_prices.get(tier, stall_doc.price)

	# If Online payment: Admin booking also places the stall on a strict 10-minute HOLD!
	if not is_block and payment_mode == "Online" and (create_order or (not rzp_payment_id and not receipt_no)):
		from connectfest.services.payments import create_razorpay_order
		order_res = create_razorpay_order(
			registration_id=actual_reg_id,
			stall_number=chosen_stall,
			is_internal=True
		)
		if order_res.get("status") == "success":
			now_dt = now_datetime()
			hold_expires_at = now_dt + timedelta(minutes=10)
			hold_token = f"HLD-ADM-{uuid.uuid4().hex[:12].upper()}"

			reg_doc.stall_number = chosen_stall
			reg_doc.stall_category = tier
			reg_doc.amount = final_amount
			reg_doc.payment_mode = "Online"
			reg_doc.payment_status = "Pending"
			if utr_number:
				reg_doc.utr_number = utr_number
			if saved_image:
				reg_doc.payment_image = saved_image
			if remarks:
				reg_doc.remarks = remarks
			if order_res.get("order") and order_res["order"].get("id"):
				reg_doc.razorpay_order_id = order_res["order"]["id"]
			reg_doc.save(ignore_permissions=True)

			# 1. Set Authoritative Redis Hold Lock (600 seconds = 10 minutes) FIRST!
			cache = frappe.cache()
			try:
				raw_lock_key = cache.make_key(f"{STALL_LOCK_PREFIX}{chosen_stall}")
				lock_data = {
					"token": hold_token,
					"stall_number": chosen_stall,
					"name": reg_doc.full_name,
					"company": reg_doc.company_name,
					"email": reg_doc.email,
					"mobile": reg_doc.mobile_no,
					"registration": actual_reg_id,
					"mode": "Online",
					"admin": True,
				}
				cache.set(raw_lock_key, json.dumps(lock_data), ex=600)
			except Exception:
				try:
					cache.set(raw_lock_key, hold_token, ex=600)
				except Exception:
					pass


			# 2. Update stall record in DB
			frappe.db.set_value("ConnectFest Stall", chosen_stall, {
				"status": "Hold",
				"hold_token": hold_token,
				"hold_expires_at": hold_expires_at,
				"booked_by_registration": actual_reg_id,
				"booked_by_name": reg_doc.full_name,
				"booked_by_company": reg_doc.company_name,
				"booked_by_email": reg_doc.email,
				"booked_by_mobile": reg_doc.mobile_no,
				"payment_mode": "Online",
				"is_blocked_by_admin": 0,
				"blocked_reason": None,
			}, update_modified=True)

			from connectfest.services.stalls import _update_cnr_member_booking, invalidate_stalls_cache
			cnr_member_id = _update_cnr_member_booking(
				mobile_no=reg_doc.mobile_no,
				email=reg_doc.email,
				full_name=reg_doc.full_name,
				company_name=reg_doc.company_name,
				industry=getattr(reg_doc, "industry", "") or industry,
				chapter_name=getattr(reg_doc, "chapter_name", "") or chapter_name,
				stall_list=[chosen_stall],
				utr_number=utr_number,
				image=saved_image,
				remarks=remarks,
				is_bni_member=bool(getattr(reg_doc, "is_bni_member", 0) or is_bni_member),
				allow_merge=(allow_new or allow_existing),
			)
			frappe.db.commit()


			# Broadcast Real-Time WebSocket event to all connected floor maps
			try:
				from connectfest.services.realtime import broadcast_stall_update
				broadcast_stall_update(chosen_stall, "Hold", {
					"tier": tier,
					"price": final_amount,
					"hold_expires_at": str(hold_expires_at),
					"booked_by_company": reg_doc.company_name,
					"booked_by_name": reg_doc.full_name,
					"payment_mode": "Online",
				})
			except Exception:
				pass

			invalidate_stalls_cache()

			return {
				"status": "success",
				"action": "hold_and_order_created",
				"message": f"Stall '{chosen_stall}' placed on 10-MINUTE HOLD for Online Payment. Proceed with online payment before the timer expires.",
				"registration_id": actual_reg_id,
				"stall_number": chosen_stall,
				"stall_category": tier,
				"amount": final_amount,
				"payment_mode": "Online",
				"payment_status": "Pending",
				"hold_token": hold_token,
				"hold_expires_at": str(hold_expires_at),
				"expires_in_seconds": 600,
				"utr_number": utr_number,
				"image": saved_image,
				"remarks": remarks,
				"cnr_member_updated": cnr_member_id,
				"order": order_res.get("order"),
				"customer": order_res.get("customer"),
			}
		else:
			return order_res


	if is_block:
		block_ref = utr_number or receipt_no or f"BLOCK-{actual_reg_id}"
		reg_doc.stall_number = chosen_stall
		reg_doc.stall_category = tier
		reg_doc.amount = final_amount
		reg_doc.payment_status = "Pending"
		reg_doc.payment_mode = "Block"
		reg_doc.status = "Registered"
		reg_doc.razorpay_payment_id = block_ref
		reg_doc.razorpay_order_id = remarks or f"admin_block_{actual_reg_id}"
		reg_doc.razorpay_signature = "admin_blocked"
		if utr_number:
			reg_doc.utr_number = utr_number
		if saved_image:
			reg_doc.payment_image = saved_image
		if remarks:
			reg_doc.remarks = remarks
		reg_doc.save(ignore_permissions=True)

		stall_doc.reload()
		stall_doc.status = "Blocked"
		if hasattr(stall_doc, "payment_mode") or frappe.db.has_column("ConnectFest Stall", "payment_mode"):
			stall_doc.payment_mode = "Block"
		stall_doc.booked_by_registration = actual_reg_id
		stall_doc.booked_by_name = reg_doc.full_name
		stall_doc.booked_by_company = reg_doc.company_name
		stall_doc.booked_by_email = reg_doc.email
		stall_doc.booked_by_mobile = reg_doc.mobile_no
		stall_doc.hold_token = ""
		stall_doc.hold_expires_at = None
		stall_doc.is_blocked_by_admin = 1
		stall_doc.blocked_reason = remarks or f"Blocked by Admin for {reg_doc.full_name} ({reg_doc.company_name})"
		stall_doc.save(ignore_permissions=True)

		from connectfest.services.stalls import _update_cnr_member_booking, invalidate_stalls_cache
		cnr_member_id = _update_cnr_member_booking(
			mobile_no=reg_doc.mobile_no,
			email=reg_doc.email,
			full_name=reg_doc.full_name,
			company_name=reg_doc.company_name,
			industry=getattr(reg_doc, "industry", "") or industry,
			chapter_name=getattr(reg_doc, "chapter_name", "") or chapter_name,
			stall_list=[chosen_stall],
			utr_number=utr_number,
			image=saved_image,
			remarks=remarks,
			is_bni_member=bool(getattr(reg_doc, "is_bni_member", 0) or is_bni_member),
			allow_merge=(allow_new or allow_existing),
		)

		frappe.db.commit()
		invalidate_stalls_cache()

		try:
			cache = frappe.cache()
			cache.delete(cache.make_key(f"{STALL_LOCK_PREFIX}{chosen_stall}"))
			cache.delete(cache.make_key(f"connectfest:stall_lock:{chosen_stall}"))
		except Exception:
			pass

		try:
			from connectfest.services.realtime import broadcast_stall_update
			broadcast_stall_update(chosen_stall, "Blocked", {
				"booked_by_registration": actual_reg_id,
				"booked_by_name": reg_doc.full_name,
				"booked_by_company": reg_doc.company_name,
				"payment_mode": "Block",
			})
		except Exception:
			pass

		return {
			"status": "success",
			"action": "blocked",
			"message": f"Stall {chosen_stall} blocked successfully for {reg_doc.full_name}.",
			"registration_id": actual_reg_id,
			"exhibitor_name": reg_doc.full_name,
			"company_name": reg_doc.company_name,
			"email": reg_doc.email,
			"mobile_no": reg_doc.mobile_no,
			"stall_number": chosen_stall,
			"stall_category": tier,
			"amount": final_amount,
			"payment_mode": "Block",
			"payment_status": "Pending",
			"booking_status": "Blocked",
			"utr_number": utr_number,
			"image": saved_image,
			"remarks": remarks,
			"cnr_member_updated": cnr_member_id,
		}

	now_str = now_datetime().strftime("%Y-%m-%d %H:%M:%S")
	ref_id = rzp_payment_id or receipt_no or f"{payment_mode.upper()}-ADMIN-{now_datetime().strftime('%y%m%d%H%M%S')}"

	# Update registration doc
	reg_doc.stall_number = chosen_stall
	reg_doc.stall_category = tier
	reg_doc.amount = final_amount
	reg_doc.payment_status = "Paid"
	reg_doc.payment_mode = payment_mode
	reg_doc.status = "Registered"
	reg_doc.razorpay_payment_id = ref_id
	reg_doc.payment_date = now_str
	if utr_number:
		reg_doc.utr_number = utr_number
	if saved_image:
		reg_doc.payment_image = saved_image
	if remarks:
		reg_doc.remarks = remarks
	if not getattr(reg_doc, "pass_code", None) or str(reg_doc.pass_code).startswith("CF-2611-"):
		from connectfest.services.common import generate_secure_pass_code
		reg_doc.pass_code = generate_secure_pass_code("CF")
	reg_doc.qr_payload = reg_doc.pass_code
	if getattr(reg_doc, "pass_2_name", None) and str(reg_doc.pass_2_name).strip():
		if not getattr(reg_doc, "pass_2_pass_code", None) or str(reg_doc.pass_2_pass_code).startswith("CF-2611-") or str(reg_doc.pass_2_pass_code).endswith("-P2"):
			from connectfest.services.common import generate_secure_pass_code
			reg_doc.pass_2_pass_code = generate_secure_pass_code("CF")
		reg_doc.pass_2_qr_payload = reg_doc.pass_2_pass_code
	else:
		reg_doc.pass_2_pass_code = ""
		reg_doc.pass_2_qr_payload = ""
	reg_doc.save(ignore_permissions=True)

	# Update stall doc
	stall_doc.reload()
	stall_doc.status = "Booked"
	if hasattr(stall_doc, "payment_mode") or frappe.db.has_column("ConnectFest Stall", "payment_mode"):
		stall_doc.payment_mode = payment_mode
	stall_doc.booked_by_registration = actual_reg_id
	stall_doc.booked_by_name = reg_doc.full_name
	stall_doc.booked_by_company = reg_doc.company_name
	stall_doc.booked_by_email = reg_doc.email
	stall_doc.booked_by_mobile = reg_doc.mobile_no
	stall_doc.hold_token = ""
	stall_doc.hold_expires_at = None
	stall_doc.is_blocked_by_admin = 0
	stall_doc.blocked_reason = None
	stall_doc.save(ignore_permissions=True)

	from connectfest.services.stalls import _update_cnr_member_booking, invalidate_stalls_cache
	cnr_member_id = _update_cnr_member_booking(
		mobile_no=reg_doc.mobile_no,
		email=reg_doc.email,
		full_name=reg_doc.full_name,
		company_name=reg_doc.company_name,
		industry=getattr(reg_doc, "industry", "") or industry,
		chapter_name=getattr(reg_doc, "chapter_name", "") or chapter_name,
		stall_list=[chosen_stall],
		utr_number=utr_number,
		image=saved_image,
		remarks=remarks,
		is_bni_member=bool(getattr(reg_doc, "is_bni_member", 0) or is_bni_member),
		allow_merge=(allow_new or allow_existing),
	)

	frappe.db.commit()
	invalidate_stalls_cache()

	# Clear Redis locks
	try:
		cache = frappe.cache()
		cache.delete(cache.make_key(f"{STALL_LOCK_PREFIX}{chosen_stall}"))
		cache.delete(cache.make_key(f"connectfest:stall_lock:{chosen_stall}"))
	except Exception:
		pass

	# Send Confirmation Email & WhatsApp asynchronously (sub-30ms HTTP response)
	site_name = getattr(getattr(frappe, "local", None), "site", "connectfest.localhost") or "connectfest.localhost"
	try:
		_notification_executor.submit(
			_dispatch_confirmation_notifications,
			site_name,
			actual_reg_id,
			chosen_stall,
			payment_mode,
			ref_id,
			now_str,
		)
	except Exception:
		try:
			from connectfest.services.notifications import send_booking_confirmation_email
			send_booking_confirmation_email(
				registration_id=actual_reg_id,
				stall_numbers=chosen_stall,
				payment_mode=payment_mode,
				razorpay_payment_id=ref_id,
				payment_date=now_str
			)
		except Exception:
			pass

	if hasattr(frappe.local, "message_log"):
		frappe.local.message_log = [m for m in getattr(frappe.local, "message_log", []) if "Email Account" not in str(m)]
	if hasattr(frappe, "response") and isinstance(frappe.response, dict) and "_server_messages" in frappe.response:
		del frappe.response["_server_messages"]

	res_adm = {
		"status": "success",
		"message": f"Payment of ₹{final_amount:,.2f} recorded via {payment_mode} successfully! Stall {chosen_stall} is Confirmed.",
		"registration_id": actual_reg_id,
		"exhibitor_name": reg_doc.full_name,
		"company_name": reg_doc.company_name,
		"email": reg_doc.email,
		"mobile_no": reg_doc.mobile_no,
		"stall_number": chosen_stall,
		"stall_category": tier,
		"amount": final_amount,
		"payment_mode": payment_mode,
		"payment_status": "Paid",
		"booking_status": "Confirmed",
		"receipt_reference": ref_id,
		"payment_date": now_str,
		"pass_code": reg_doc.pass_code,
		"utr_number": utr_number,
		"image": saved_image,
		"remarks": remarks,
		"cnr_member_updated": cnr_member_id,
	}
	return res_adm

