import json
import frappe
from frappe.utils import cint, now_datetime, strip_html
from connectfest.services.common import (
	check_rate_limit,
	extract_request_data,
	format_full_url,
	handle_api_errors,
	parse_boolean,
	safe_str,
)


def _get_exhibitor_paid_stalls(sess_user):
	"""Returns all confirmed (Paid) stall registrations owned by the authenticated user."""
	if not sess_user or sess_user == "Guest":
		return []

	em = str(sess_user).strip().lower()
	user_mob = (
		frappe.db.get_value("User", sess_user, "mobile_no")
		or frappe.db.get_value("User", sess_user, "phone")
		or ""
	).strip()

	rows = frappe.db.sql(
		"""
		SELECT name, registration_id, full_name, company_name, email, mobile_no, stall_number, stall_category
		FROM `tabConnectFest Registration`
		WHERE payment_status = 'Paid'
		  AND stall_number IS NOT NULL AND stall_number != ''
		  AND (LOWER(TRIM(email)) = %(em)s OR (%(mob)s != '' AND mobile_no = %(mob)s))
		ORDER BY creation ASC
		""",
		{"em": em, "mob": user_mob},
		as_dict=True,
	)
	return rows


def _extract_qr_code_token(raw_input):
	"""Normalizes raw QR string / JSON payload / pass code into a clean pass_code token."""
	raw = str(raw_input or "").strip()
	if not raw:
		return "", False

	is_pass_2 = ("-P2" in raw.upper()) or (raw.endswith("-2") and not raw.upper().startswith("CF27-"))
	code = raw

	if code.startswith("{") and code.endswith("}"):
		try:
			obj = json.loads(code)
			code = str(obj.get("pass_code") or obj.get("code") or obj.get("registration_id") or code).strip()
			if cint(obj.get("pass_index") or 0) == 2:
				is_pass_2 = True
		except Exception:
			pass

	if ":" in code:
		parts = code.split(":")
		found_code = None
		for p in parts:
			p_clean = p.strip()
			if p_clean.upper().startswith(("CF27-", "VIS-", "CF-", "BNI-", "EXH-")):
				found_code = p_clean
				break
		if found_code:
			code = found_code
		elif len(parts) >= 4 and parts[1].strip().upper() == "EXHIBITOR":
			code = parts[3].strip() or parts[2].strip()
		elif len(parts) >= 2:
			code = parts[1].strip()

	if "-P2" in code.upper():
		is_pass_2 = True

	return code.strip(), is_pass_2


def _resolve_scanned_attendee(raw_input):
	"""
	Resolves a scanned Visitor, Exhibitor, or BNI Event Attendee strictly by their QR / Pass Code.
	Never allows unverified raw email/phone enumeration without a pass code.
	"""
	code, is_pass_2 = _extract_qr_code_token(raw_input)
	if not code:
		return None

	no_hyphen = code.replace("-", "").strip().upper()
	base_code = code.rsplit("-", 1)[0] if ("-P2" in code.upper() or code.endswith("-2")) else code

	# 1. Check Visitor Registration
	visitor = frappe.db.sql(
		"""
		SELECT name, registration_id, full_name, company_name, email, mobile_no,
		       pass_code, area_of_interest, visitor_image
		FROM `tabConnectFest Visitor Registration`
		WHERE pass_code = %(code)s
		   OR REPLACE(IFNULL(pass_code, ''), '-', '') = %(no_hyphen)s
		   OR registration_id = %(code)s
		   OR name = %(code)s
		LIMIT 1
		""",
		{"code": code, "no_hyphen": no_hyphen},
		as_dict=True,
	)
	if visitor:
		v = visitor[0]
		return {
			"lead_type": "Visitor",
			"scanned_pass_code": v.get("pass_code") or v.get("registration_id") or code,
			"scanned_registration_id": v.get("registration_id") or v.get("name"),
			"lead_name": v.get("full_name") or "",
			"lead_company": v.get("company_name") or "",
			"lead_email": v.get("email") or "",
			"lead_mobile": v.get("mobile_no") or "",
			"lead_stall_number": "",
			"lead_industry": "",
			"lead_segment": "",
			"lead_location": "",
			"area_of_interest": v.get("area_of_interest") or "",
			"lead_image": v.get("visitor_image") or "",
		}

	# 2. Check Paid Exhibitor Registration (Pass 1 & Co-Exhibitor Pass 2)
	exhibitor = None
	if is_pass_2:
		exhibitor = frappe.db.sql(
			"""
			SELECT name, registration_id, full_name, company_name, company_logo, location,
			       industry, segment, email, mobile_no, stall_number, pass_code, pass_1_image,
			       pass_2_name, pass_2_image, pass_2_mobile, pass_2_email, pass_2_pass_code
			FROM `tabConnectFest Registration`
			WHERE payment_status = 'Paid'
			  AND stall_number IS NOT NULL AND stall_number != ''
			  AND (
			      pass_2_pass_code = %(code)s
			      OR REPLACE(IFNULL(pass_2_pass_code, ''), '-', '') = %(no_hyphen)s
			      OR registration_id = %(base)s
			      OR name = %(base)s
			  )
			LIMIT 1
			""",
			{"code": code, "no_hyphen": no_hyphen, "base": base_code},
			as_dict=True,
		)

	matched_p2 = False
	if exhibitor:
		matched_p2 = True
	else:
		exhibitor = frappe.db.sql(
			"""
			SELECT name, registration_id, full_name, company_name, company_logo, location,
			       industry, segment, email, mobile_no, stall_number, pass_code, pass_1_image,
			       pass_2_name, pass_2_image, pass_2_mobile, pass_2_email, pass_2_pass_code
			FROM `tabConnectFest Registration`
			WHERE payment_status = 'Paid'
			  AND stall_number IS NOT NULL AND stall_number != ''
			  AND (
			      pass_code = %(code)s
			      OR REPLACE(IFNULL(pass_code, ''), '-', '') = %(no_hyphen)s
			      OR pass_2_pass_code = %(code)s
			      OR REPLACE(IFNULL(pass_2_pass_code, ''), '-', '') = %(no_hyphen)s
			      OR registration_id = %(code)s
			      OR name = %(code)s
			  )
			LIMIT 1
			""",
			{"code": code, "no_hyphen": no_hyphen},
			as_dict=True,
		)
		if exhibitor:
			rec_tmp = exhibitor[0]
			p2_c = str(rec_tmp.get("pass_2_pass_code") or "")
			if p2_c and (p2_c == code or p2_c.replace("-", "").upper() == no_hyphen):
				matched_p2 = True

	if exhibitor:
		e = exhibitor[0]
		if matched_p2 and e.get("pass_2_name"):
			return {
				"lead_type": "Exhibitor",
				"scanned_pass_code": e.get("pass_2_pass_code") or code,
				"scanned_registration_id": e.get("registration_id") or e.get("name"),
				"lead_name": e.get("pass_2_name") or e.get("full_name") or "",
				"lead_company": e.get("company_name") or "",
				"lead_email": e.get("pass_2_email") or e.get("email") or "",
				"lead_mobile": e.get("pass_2_mobile") or e.get("mobile_no") or "",
				"lead_stall_number": e.get("stall_number") or "",
				"lead_industry": e.get("industry") or "",
				"lead_segment": e.get("segment") or "",
				"lead_location": e.get("location") or "",
				"area_of_interest": "",
				"lead_image": e.get("pass_2_image") or e.get("pass_1_image") or e.get("company_logo") or "",
			}
		return {
			"lead_type": "Exhibitor",
			"scanned_pass_code": e.get("pass_code") or e.get("registration_id") or code,
			"scanned_registration_id": e.get("registration_id") or e.get("name"),
			"lead_name": e.get("full_name") or "",
			"lead_company": e.get("company_name") or "",
			"lead_email": e.get("email") or "",
			"lead_mobile": e.get("mobile_no") or "",
			"lead_stall_number": e.get("stall_number") or "",
			"lead_industry": e.get("industry") or "",
			"lead_segment": e.get("segment") or "",
			"lead_location": e.get("location") or "",
			"area_of_interest": "",
			"lead_image": e.get("pass_1_image") or e.get("company_logo") or "",
		}

	# 3. Check BNI Event Registration
	if frappe.db.table_exists("ConnectFest BNI Event Registration"):
		evt = frappe.db.sql(
			"""
			SELECT name, registration_id, full_name, company_name, location,
			       industry, segment, email, mobile_no, pass_code
			FROM `tabConnectFest BNI Event Registration`
			WHERE pass_code = %(code)s
			   OR REPLACE(IFNULL(pass_code, ''), '-', '') = %(no_hyphen)s
			   OR registration_id = %(code)s
			   OR name = %(code)s
			LIMIT 1
			""",
			{"code": code, "no_hyphen": no_hyphen},
			as_dict=True,
		)
		if evt:
			ev = evt[0]
			return {
				"lead_type": "Event Attendee",
				"scanned_pass_code": ev.get("pass_code") or ev.get("registration_id") or code,
				"scanned_registration_id": ev.get("registration_id") or ev.get("name"),
				"lead_name": ev.get("full_name") or "",
				"lead_company": ev.get("company_name") or "",
				"lead_email": ev.get("email") or "",
				"lead_mobile": ev.get("mobile_no") or "",
				"lead_stall_number": "",
				"lead_industry": ev.get("industry") or "",
				"lead_segment": ev.get("segment") or "",
				"lead_location": ev.get("location") or "",
				"area_of_interest": "",
				"lead_image": "",
			}

	return None


def _format_lead_row(r):
	"""Formats a ConnectFest Stall Lead record cleanly for API responses."""
	d = dict(r)
	lead_id = d.get("name") or d.get("lead_id") or ""
	d["lead_id"] = lead_id
	d["lead_image"] = format_full_url(d.get("lead_image") or "")
	if d.get("scanned_at") is not None:
		d["scanned_at"] = str(d["scanned_at"])
	if d.get("creation") is not None:
		d["creation"] = str(d["creation"])
	if d.get("modified") is not None:
		d["modified"] = str(d["modified"])
	return d


def _is_lead_owner(lead_doc, sess_user, paid_stalls=None):
	"""Checks whether the logged-in exhibitor owns the captured stall lead."""
	em = str(sess_user or "").strip().lower()
	if (lead_doc.exhibitor_email or "").strip().lower() == em:
		return True
	stalls = paid_stalls if paid_stalls is not None else _get_exhibitor_paid_stalls(sess_user)
	owned_stalls = {str(s.get("stall_number") or "").upper() for s in stalls if s.get("stall_number")}
	return str(lead_doc.exhibitor_stall_number or "").upper() in owned_stalls


@handle_api_errors("ConnectFest Scan Stall Lead Error")
def scan_stall_lead(**kwargs):
	"""
	Exhibitor Lead Capture (CREATE / SCAN QR + Remarks):
	- Logged-in Exhibitor with a confirmed (Paid) stall scans a Visitor, Exhibitor, or Event Attendee QR/Pass Code.
	- Captures attendee details + custom remarks (e.g. 'Intha visitor ERP ketrukanga') into 'ConnectFest Stall Lead'.
	"""
	from connectfest.services.auth import is_admin_user, resolve_authenticated_session_user

	sess_user, _ = resolve_authenticated_session_user(**kwargs)
	if not sess_user or sess_user == "Guest":
		frappe.local.response["http_status_code"] = 401
		return {
			"status": "unauthorized",
			"message": "Authentication required! Please log in as a confirmed Exhibitor to scan leads.",
		}

	if not check_rate_limit(f"stall_lead_scan:{sess_user.lower()}", limit=60, window_secs=60):
		frappe.local.response["http_status_code"] = 429
		return {
			"status": "error",
			"message": "Too many lead scan requests. Please wait a minute and try again.",
		}

	data = extract_request_data(kwargs)
	super_admin = is_admin_user(sess_user)
	paid_stalls = _get_exhibitor_paid_stalls(sess_user)

	req_stall = safe_str(
		data.get("exhibitor_stall_number")
		or data.get("my_stall_number")
		or data.get("stall_number")
		or kwargs.get("exhibitor_stall_number")
	).upper()

	chosen_stall = None
	if paid_stalls:
		if req_stall:
			for s in paid_stalls:
				if str(s.get("stall_number") or "").upper() == req_stall:
					chosen_stall = s
					break
			if not chosen_stall and not super_admin:
				frappe.local.response["http_status_code"] = 403
				return {
					"status": "forbidden",
					"message": f"Access Denied: Stall '{req_stall}' does not belong to your confirmed bookings.",
				}
		if not chosen_stall:
			chosen_stall = paid_stalls[0]

	if not chosen_stall and super_admin and req_stall:
		stall_reg = frappe.db.get_all(
			"ConnectFest Registration",
			filters={"stall_number": req_stall, "payment_status": "Paid"},
			fields=["name", "registration_id", "full_name", "company_name", "email", "mobile_no", "stall_number"],
			limit=1,
		)
		if stall_reg:
			chosen_stall = stall_reg[0]
		else:
			frappe.local.response["http_status_code"] = 404
			return {"status": "error", "message": f"No paid booking found for stall '{req_stall}'."}

	if not chosen_stall:
		frappe.local.response["http_status_code"] = 403
		return {
			"status": "forbidden",
			"message": "Access Denied: You must have a confirmed (Paid) stall booking to scan visitor or exhibitor QR codes.",
		}

	raw_code = safe_str(
		data.get("pass_code")
		or data.get("qr_code")
		or data.get("code")
		or data.get("qr_payload")
		or kwargs.get("pass_code")
		or kwargs.get("qr_code")
		or kwargs.get("code")
	)
	if not raw_code:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "pass_code or qr_code is required to scan a lead."}

	attendee = _resolve_scanned_attendee(raw_code)
	if not attendee:
		frappe.local.response["http_status_code"] = 404
		return {"status": "error", "message": "Invalid QR / Pass Code! No matching Visitor or Exhibitor found."}

	exh_stall = str(chosen_stall.get("stall_number") or "").upper()
	if attendee["lead_type"] == "Exhibitor" and (attendee.get("lead_stall_number") or "").upper() == exh_stall:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "You cannot scan your own stall pass as a lead."}

	raw_remarks = data.get("remarks") if data.get("remarks") is not None else (data.get("notes") or kwargs.get("remarks") or "")
	remarks = strip_html(str(raw_remarks or "")).strip()[:2000]

	existing_name = frappe.db.get_value(
		"ConnectFest Stall Lead",
		{
			"exhibitor_stall_number": exh_stall,
			"scanned_pass_code": attendee["scanned_pass_code"],
		},
		"name",
	)

	if parse_boolean(data.get("preview_only", 0)):
		return {
			"status": "success",
			"preview": True,
			"already_captured": bool(existing_name),
			"existing_lead_id": existing_name or None,
			"exhibitor_stall_number": exh_stall,
			"attendee": {
				**attendee,
				"lead_image": format_full_url(attendee.get("lead_image") or ""),
			},
		}

	if existing_name:
		existing_doc = frappe.get_doc("ConnectFest Stall Lead", existing_name)
		explicit_no_upsert = ("upsert" in data and not parse_boolean(data.get("upsert"))) or (
			"update_if_exists" in data and not parse_boolean(data.get("update_if_exists"))
		)
		if explicit_no_upsert:
			frappe.local.response["http_status_code"] = 409
			return {
				"status": "error",
				"error_type": "duplicate_lead",
				"message": f"'{attendee['lead_name']}' ({attendee['scanned_pass_code']}) is already in your Stall {exh_stall} lead list!",
				"lead_id": existing_doc.name,
				"lead": _format_lead_row(existing_doc.as_dict()),
			}
		has_remarks_input = "remarks" in data or "notes" in data or kwargs.get("remarks") is not None
		if has_remarks_input:
			existing_doc.remarks = remarks
			existing_doc.flags.ignore_permissions = True
			existing_doc.save(ignore_permissions=True)
			frappe.db.commit()
		return {
			"status": "success",
			"action": "updated",
			"already_exists": True,
			"message": (
				f"Remarks updated for existing lead '{attendee['lead_name']}' in Stall {exh_stall}."
				if has_remarks_input
				else f"Lead '{attendee['lead_name']}' is already in Stall {exh_stall} lead list."
			),
			"lead_id": existing_doc.name,
			"lead": _format_lead_row(existing_doc.as_dict()),
		}

	now_str = now_datetime().strftime("%Y-%m-%d %H:%M:%S")
	lead_doc = frappe.get_doc({
		"doctype": "ConnectFest Stall Lead",
		"exhibitor_stall_number": exh_stall,
		"exhibitor_registration_id": chosen_stall.get("registration_id") or chosen_stall.get("name"),
		"exhibitor_name": chosen_stall.get("full_name") or "",
		"exhibitor_company": chosen_stall.get("company_name") or "",
		"exhibitor_email": (chosen_stall.get("email") or sess_user).strip().lower(),
		"exhibitor_mobile": chosen_stall.get("mobile_no") or "",
		"lead_type": attendee["lead_type"],
		"scanned_pass_code": attendee["scanned_pass_code"],
		"scanned_registration_id": attendee["scanned_registration_id"],
		"lead_name": attendee["lead_name"],
		"lead_company": attendee["lead_company"],
		"lead_email": attendee["lead_email"],
		"lead_mobile": attendee["lead_mobile"],
		"lead_stall_number": attendee["lead_stall_number"],
		"lead_industry": attendee["lead_industry"],
		"lead_segment": attendee["lead_segment"],
		"lead_location": attendee["lead_location"],
		"area_of_interest": attendee["area_of_interest"],
		"lead_image": attendee["lead_image"],
		"remarks": remarks,
		"scanned_at": now_str,
	})
	lead_doc.flags.ignore_permissions = True
	lead_doc.insert()
	frappe.db.commit()

	frappe.local.response["http_status_code"] = 201
	return {
		"status": "success",
		"action": "created",
		"message": f"Lead '{attendee['lead_name']}' added to Stall {exh_stall} lead list!",
		"lead_id": lead_doc.name,
		"lead": _format_lead_row(lead_doc.as_dict()),
	}


@handle_api_errors("ConnectFest Get My Stall Leads Error")
def get_my_stall_leads(**kwargs):
	"""
	Exhibitor Lead Capture (READ OWN):
	Lists only leads captured by the authenticated Exhibitor's own paid stall(s).
	"""
	from connectfest.services.auth import resolve_authenticated_session_user

	sess_user, _ = resolve_authenticated_session_user(**kwargs)
	if not sess_user or sess_user == "Guest":
		frappe.local.response["http_status_code"] = 401
		return {
			"status": "unauthorized",
			"message": "Authentication required! Please log in to view your stall leads.",
		}

	paid_stalls = _get_exhibitor_paid_stalls(sess_user)
	if not paid_stalls:
		frappe.local.response["http_status_code"] = 403
		return {
			"status": "forbidden",
			"message": "Only exhibitors with a confirmed (Paid) stall booking can access stall leads.",
		}

	my_stall_nums = [str(s.get("stall_number") or "").upper() for s in paid_stalls if s.get("stall_number")]
	data = extract_request_data(kwargs)
	filter_stall = safe_str(data.get("stall_number") or data.get("exhibitor_stall_number")).upper()
	filter_type = safe_str(data.get("lead_type")).strip()
	search = safe_str(data.get("search") or data.get("q")).lower()
	page = max(1, cint(data.get("page") or 1))
	raw_limit = data.get("limit") if data.get("limit") is not None else 50
	limit = 0 if str(raw_limit).lower() in ("all", "0") else min(500, max(1, cint(raw_limit)))

	if filter_stall:
		if filter_stall not in my_stall_nums:
			frappe.local.response["http_status_code"] = 403
			return {"status": "forbidden", "message": f"Access Denied: Stall '{filter_stall}' does not belong to your account."}
		target_stalls = [filter_stall]
	else:
		target_stalls = my_stall_nums

	filters = {"exhibitor_stall_number": ("in", target_stalls)}
	if filter_type in ("Visitor", "Exhibitor", "Event Attendee"):
		filters["lead_type"] = filter_type

	rows = frappe.get_all(
		"ConnectFest Stall Lead",
		filters=filters,
		fields=["*"],
		order_by="scanned_at desc, creation desc",
		limit_page_length=0,
	)

	formatted = []
	for r in rows:
		item = _format_lead_row(r)
		if search:
			hay = " ".join([
				str(item.get("lead_name") or ""),
				str(item.get("lead_company") or ""),
				str(item.get("lead_mobile") or ""),
				str(item.get("lead_email") or ""),
				str(item.get("scanned_pass_code") or ""),
				str(item.get("lead_stall_number") or ""),
				str(item.get("lead_industry") or ""),
				str(item.get("area_of_interest") or ""),
				str(item.get("remarks") or ""),
			]).lower()
			if search not in hay:
				continue
		formatted.append(item)

	total = len(formatted)
	visitors_cnt = sum(1 for x in formatted if x.get("lead_type") == "Visitor")
	exhibitors_cnt = sum(1 for x in formatted if x.get("lead_type") == "Exhibitor")
	events_cnt = sum(1 for x in formatted if x.get("lead_type") == "Event Attendee")

	if limit > 0:
		start = (page - 1) * limit
		paginated = formatted[start : start + limit]
		total_pages = max(1, (total + limit - 1) // limit)
	else:
		paginated = formatted
		total_pages = 1

	return {
		"status": "success",
		"my_stalls": my_stall_nums,
		"summary": {
			"total_leads": total,
			"visitors": visitors_cnt,
			"exhibitors": exhibitors_cnt,
			"event_attendees": events_cnt,
			"page": page,
			"page_size": limit if limit > 0 else total,
			"total_pages": total_pages,
		},
		"leads": paginated,
	}


@handle_api_errors("ConnectFest Get Stall Lead Error")
def get_stall_lead(lead_id=None, **kwargs):
	"""
	Get single Stall Lead detail:
	Allowed for the lead's stall owner, Super Admin, or users with the GET-only 'stall_leads' RBAC role.
	"""
	from connectfest.services.auth import has_module_access, is_admin_user, resolve_authenticated_session_user

	sess_user, _ = resolve_authenticated_session_user(**kwargs)
	if not sess_user or sess_user == "Guest":
		frappe.local.response["http_status_code"] = 401
		return {"status": "unauthorized", "message": "Authentication required!"}

	data = extract_request_data(kwargs)
	target_id = safe_str(lead_id or data.get("lead_id") or data.get("name") or data.get("id"))
	if not target_id:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "lead_id is required."}

	if not frappe.db.exists("ConnectFest Stall Lead", target_id):
		frappe.local.response["http_status_code"] = 404
		return {"status": "error", "message": f"Stall lead '{target_id}' not found."}

	doc = frappe.get_doc("ConnectFest Stall Lead", target_id)
	allowed = (
		is_admin_user(sess_user)
		or has_module_access(sess_user, "stall_leads")
		or _is_lead_owner(doc, sess_user)
	)
	if not allowed:
		frappe.local.response["http_status_code"] = 403
		return {"status": "forbidden", "message": "Access Denied: You are not authorized to view this stall lead."}

	return {
		"status": "success",
		"lead_id": doc.name,
		"lead": _format_lead_row(doc.as_dict()),
	}


@handle_api_errors("ConnectFest Update Stall Lead Error")
def update_stall_lead(lead_id=None, **kwargs):
	"""
	Exhibitor Lead Capture (UPDATE REMARKS):
	Only the stall owner who captured the lead or Super Admin can edit remarks.
	Users with GET-only 'stall_leads' role are strictly blocked (403).
	"""
	from connectfest.services.auth import is_admin_user, resolve_authenticated_session_user

	sess_user, _ = resolve_authenticated_session_user(**kwargs)
	if not sess_user or sess_user == "Guest":
		frappe.local.response["http_status_code"] = 401
		return {"status": "unauthorized", "message": "Authentication required!"}

	data = extract_request_data(kwargs)
	target_id = safe_str(lead_id or data.get("lead_id") or data.get("name") or data.get("id"))
	paid_stalls = _get_exhibitor_paid_stalls(sess_user)

	if not target_id:
		raw_pass = safe_str(data.get("pass_code") or data.get("scanned_pass_code") or data.get("code"))
		if raw_pass and paid_stalls:
			clean_tok, _ = _extract_qr_code_token(raw_pass)
			my_stalls = [str(s.get("stall_number") or "").upper() for s in paid_stalls if s.get("stall_number")]
			target_id = frappe.db.get_value(
				"ConnectFest Stall Lead",
				{"exhibitor_stall_number": ("in", my_stalls), "scanned_pass_code": clean_tok},
				"name",
			) or ""

	if not target_id:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "lead_id is required."}

	if not frappe.db.exists("ConnectFest Stall Lead", target_id):
		frappe.local.response["http_status_code"] = 404
		return {"status": "error", "message": f"Stall lead '{target_id}' not found."}

	doc = frappe.get_doc("ConnectFest Stall Lead", target_id)
	if not is_admin_user(sess_user) and not _is_lead_owner(doc, sess_user, paid_stalls=paid_stalls):
		frappe.local.response["http_status_code"] = 403
		return {"status": "forbidden", "message": "Access Denied: You can only edit remarks on your own stall leads."}

	raw_remarks = data.get("remarks") if "remarks" in data else (data.get("notes") if "notes" in data else kwargs.get("remarks"))
	if raw_remarks is None:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "remarks field is required."}

	doc.remarks = strip_html(str(raw_remarks)).strip()[:2000]
	doc.flags.ignore_permissions = True
	doc.save(ignore_permissions=True)
	frappe.db.commit()

	return {
		"status": "success",
		"message": f"Remarks updated for lead '{doc.lead_name or doc.name}'.",
		"lead_id": doc.name,
		"lead": _format_lead_row(doc.as_dict()),
	}


@handle_api_errors("ConnectFest Delete Stall Lead Error")
def delete_stall_lead(lead_id=None, **kwargs):
	"""
	Exhibitor Lead Capture (SINGLE / BULK DELETE):
	Only the stall owner who captured the lead or Super Admin can delete leads.
	Users with GET-only 'stall_leads' role are strictly blocked (403).
	"""
	from connectfest.services.auth import is_admin_user, resolve_authenticated_session_user

	sess_user, _ = resolve_authenticated_session_user(**kwargs)
	if not sess_user or sess_user == "Guest":
		frappe.local.response["http_status_code"] = 401
		return {"status": "unauthorized", "message": "Authentication required!"}

	data = extract_request_data(kwargs)
	super_admin = is_admin_user(sess_user)
	paid_stalls = _get_exhibitor_paid_stalls(sess_user)

	is_select_all = any(
		parse_boolean(data.get(k)) or str(data.get(k) or "").strip().lower() in ("all", "select_all", "delete_all")
		for k in ("select_all", "delete_all", "all")
	)

	raw_list = data.get("lead_ids") or data.get("ids") or kwargs.get("lead_ids") or kwargs.get("ids")
	raw_single = lead_id or data.get("lead_id") or data.get("name") or data.get("id") or ""

	target_ids = []
	if is_select_all:
		if super_admin:
			req_stall = safe_str(data.get("exhibitor_stall_number") or data.get("stall_number")).upper()
			all_filters = {"exhibitor_stall_number": req_stall} if req_stall else {}
		else:
			if not paid_stalls:
				frappe.local.response["http_status_code"] = 403
				return {"status": "forbidden", "message": "Only exhibitors with a confirmed stall can delete their leads."}
			my_stalls = [str(s.get("stall_number") or "").upper() for s in paid_stalls if s.get("stall_number")]
			all_filters = {"exhibitor_stall_number": ("in", my_stalls)}
		target_ids = frappe.get_all("ConnectFest Stall Lead", filters=all_filters, pluck="name")
		if not target_ids:
			return {"status": "success", "message": "No stall leads found to delete.", "deleted_count": 0, "deleted_ids": []}
	elif raw_list:
		items = raw_list if isinstance(raw_list, (list, tuple)) else str(raw_list).split(",")
		for it in items:
			s = str(it or "").strip()
			if s and s not in target_ids:
				target_ids.append(s)
	elif raw_single:
		items = raw_single if isinstance(raw_single, (list, tuple)) else str(raw_single).split(",")
		for it in items:
			s = str(it or "").strip()
			if s and s not in target_ids:
				target_ids.append(s)

	if not target_ids:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "lead_id, lead_ids list, or select_all=1 is required."}

	is_single = (len(target_ids) == 1) and not is_select_all and not raw_list and "," not in str(raw_single or "")

	deleted_ids = []
	forbidden_ids = []
	not_found = []

	for lid in target_ids:
		if not frappe.db.exists("ConnectFest Stall Lead", lid):
			if is_single:
				frappe.local.response["http_status_code"] = 404
				return {"status": "error", "message": f"Stall lead '{lid}' not found."}
			not_found.append(lid)
			continue

		doc = frappe.get_doc("ConnectFest Stall Lead", lid)
		if not super_admin and not _is_lead_owner(doc, sess_user, paid_stalls=paid_stalls):
			if is_single:
				frappe.local.response["http_status_code"] = 403
				return {"status": "forbidden", "message": "Access Denied: You can only delete your own stall leads."}
			forbidden_ids.append(lid)
			continue

		frappe.delete_doc("ConnectFest Stall Lead", lid, ignore_permissions=True, force=True)
		deleted_ids.append(lid)

	frappe.db.commit()

	if is_single and deleted_ids:
		return {
			"status": "success",
			"message": f"Stall lead '{deleted_ids[0]}' deleted successfully.",
			"lead_id": deleted_ids[0],
			"deleted": True,
		}

	return {
		"status": "success",
		"message": f"Successfully deleted {len(deleted_ids)} stall lead(s).",
		"deleted_count": len(deleted_ids),
		"deleted_ids": deleted_ids,
		"forbidden_ids": forbidden_ids,
		"not_found": not_found,
	}


@handle_api_errors("ConnectFest Admin Get Stall Leads Error")
def admin_get_stall_leads(**kwargs):
	"""
	Admin + 'stall_leads' RBAC Viewer GET-ALL API:
	Returns all exhibitor-captured stall leads across all stalls, with filters for stall_number,
	exhibitor_email, lead_type, and search (including remarks).
	"""
	from connectfest.services.auth import check_admin_permission

	err = check_admin_permission("stall leads view", **kwargs)
	if err:
		return err

	data = extract_request_data(kwargs)
	filter_stall = safe_str(data.get("exhibitor_stall_number") or data.get("stall_number")).upper()
	filter_exh_email = safe_str(data.get("exhibitor_email")).lower()
	filter_type = safe_str(data.get("lead_type")).strip()
	search = safe_str(data.get("search") or data.get("q")).lower()
	page = max(1, cint(data.get("page") or 1))
	raw_limit = data.get("limit") if data.get("limit") is not None else 50
	limit = 0 if str(raw_limit).lower() in ("all", "0") else min(500, max(1, cint(raw_limit)))

	filters = {}
	if filter_stall:
		filters["exhibitor_stall_number"] = filter_stall
	if filter_exh_email:
		filters["exhibitor_email"] = filter_exh_email
	if filter_type in ("Visitor", "Exhibitor", "Event Attendee"):
		filters["lead_type"] = filter_type

	rows = frappe.get_all(
		"ConnectFest Stall Lead",
		filters=filters,
		fields=["*"],
		order_by="scanned_at desc, creation desc",
		limit_page_length=0,
	)

	formatted = []
	for r in rows:
		item = _format_lead_row(r)
		if search:
			hay = " ".join([
				str(item.get("exhibitor_stall_number") or ""),
				str(item.get("exhibitor_name") or ""),
				str(item.get("exhibitor_company") or ""),
				str(item.get("exhibitor_email") or ""),
				str(item.get("lead_name") or ""),
				str(item.get("lead_company") or ""),
				str(item.get("lead_mobile") or ""),
				str(item.get("lead_email") or ""),
				str(item.get("scanned_pass_code") or ""),
				str(item.get("lead_stall_number") or ""),
				str(item.get("lead_industry") or ""),
				str(item.get("area_of_interest") or ""),
				str(item.get("remarks") or ""),
			]).lower()
			if search not in hay:
				continue
		formatted.append(item)

	total = len(formatted)
	visitors_cnt = sum(1 for x in formatted if x.get("lead_type") == "Visitor")
	exhibitors_cnt = sum(1 for x in formatted if x.get("lead_type") == "Exhibitor")
	events_cnt = sum(1 for x in formatted if x.get("lead_type") == "Event Attendee")
	unique_stalls = sorted({str(x.get("exhibitor_stall_number") or "") for x in formatted if x.get("exhibitor_stall_number")})

	if limit > 0:
		start = (page - 1) * limit
		paginated = formatted[start : start + limit]
		total_pages = max(1, (total + limit - 1) // limit)
	else:
		paginated = formatted
		total_pages = 1

	return {
		"status": "success",
		"summary": {
			"total_leads": total,
			"visitors": visitors_cnt,
			"exhibitors": exhibitors_cnt,
			"event_attendees": events_cnt,
			"unique_exhibitor_stalls": len(unique_stalls),
			"stall_numbers": unique_stalls,
			"page": page,
			"page_size": limit if limit > 0 else total,
			"total_pages": total_pages,
		},
		"leads": paginated,
	}
