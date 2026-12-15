import re
import secrets
import frappe
from frappe.utils import cint, now_datetime
from connectfest.services.common import (
	STALL_CACHE_PREFIX,
	STALL_LOCK_PREFIX,
	check_rate_limit,
	extract_request_data,
	format_full_url,
	generate_secure_pass_code,
	handle_api_errors,
	safe_str,
)

_REFERRAL_CHARSET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_CODE_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9_-]{3,31}$")
_PREFIX_PATTERN = re.compile(r"^[A-Z0-9]{2,8}$")


def extract_referral_code_from_data(data=None, kwargs=None):
	"""Extracts and normalizes referral_code (or referal_code) from request payload."""
	d = data or {}
	kw = kwargs or {}
	raw = (
		d.get("referral_code")
		or d.get("referal_code")
		or kw.get("referral_code")
		or kw.get("referal_code")
		or ""
	)
	if not isinstance(raw, str):
		raw = str(raw or "")
	return raw.strip().upper()


def _generate_unique_code_string(prefix="CFR"):
	"""Generates an unguessable crypto-random referral code (32^8 = 1.1e12 combinations)."""
	clean_prefix = (prefix or "CFR").strip().upper()
	if not _PREFIX_PATTERN.fullmatch(clean_prefix):
		clean_prefix = "CFR"
	for _ in range(10):
		part1 = "".join(secrets.choice(_REFERRAL_CHARSET) for _ in range(4))
		part2 = "".join(secrets.choice(_REFERRAL_CHARSET) for _ in range(4))
		candidate = f"{clean_prefix}-{part1}-{part2}"
		if not frappe.db.exists("ConnectFest Referral Code", candidate):
			return candidate
	raise RuntimeError("Unable to generate a unique referral code. Please try again.")


def _has_user_used_referral(email="", mobile_no="", exclude_reg_id=""):
	"""Checks whether this user (by email or 10-digit mobile) has already redeemed any referral code."""
	from connectfest.services.bni_members import normalize_phone_number

	em = (email or "").strip().lower()
	mob = normalize_phone_number(mobile_no) if mobile_no else ""
	raw_mob = (mobile_no or "").strip()
	mob_candidates = tuple({m for m in (mob, raw_mob) if m})

	if frappe.db.table_exists("ConnectFest Referral Code"):
		conds = []
		params = {}
		if em:
			conds.append("LOWER(TRIM(used_by_email)) = %(em)s")
			params["em"] = em
		if mob_candidates:
			conds.append("used_by_mobile IN %(mobs)s")
			params["mobs"] = mob_candidates
		if conds:
			excl_sql = " AND (used_for_registration IS NULL OR used_for_registration != %(excl)s)" if exclude_reg_id else ""
			if exclude_reg_id:
				params["excl"] = exclude_reg_id
			used_rows = frappe.db.sql(
				f"""
				SELECT name, used_for_stall, used_for_registration
				FROM `tabConnectFest Referral Code`
				WHERE status = 'Used' AND ({' OR '.join(conds)}){excl_sql}
				LIMIT 1
				""",
				params,
				as_dict=True,
			)
			if used_rows:
				return True, used_rows[0]

	if frappe.db.table_exists("ConnectFest Registration"):
		r_conds = []
		r_params = {}
		if em:
			r_conds.append("LOWER(TRIM(email)) = %(em)s")
			r_params["em"] = em
		if mob_candidates:
			r_conds.append("mobile_no IN %(mobs)s")
			r_params["mobs"] = mob_candidates
		if r_conds:
			has_ref_col = frappe.db.has_column("ConnectFest Registration", "referral_code")
			ref_check_sql = "(payment_mode = 'Referral' OR (referral_code IS NOT NULL AND referral_code != ''))" if has_ref_col else "payment_mode = 'Referral'"
			excl_reg_sql = " AND registration_id != %(excl)s AND name != %(excl)s" if exclude_reg_id else ""
			if exclude_reg_id:
				r_params["excl"] = exclude_reg_id
			reg_rows = frappe.db.sql(
				f"""
				SELECT registration_id, stall_number
				FROM `tabConnectFest Registration`
				WHERE payment_status = 'Paid'
				  AND {ref_check_sql}
				  AND ({' OR '.join(r_conds)}){excl_reg_sql}
				LIMIT 1
				""",
				r_params,
				as_dict=True,
			)
			if reg_rows:
				return True, reg_rows[0]

	return False, None


@handle_api_errors("ConnectFest Generate Referral Code Error")
def generate_referral_code(**kwargs):
	"""
	Add a custom referral code or auto-generate cryptographically secure referral code(s).
	Accessible by Super Admins and any user granted 'ConnectFest Referral Admin' access.
	"""
	from connectfest.services.auth import (
		_resolve_user_doc_name,
		check_admin_permission,
		resolve_authenticated_session_user,
	)

	err = check_admin_permission("referral code generation", **kwargs)
	if err:
		return err

	sess_user, _ = resolve_authenticated_session_user(**kwargs)
	creator = _resolve_user_doc_name(sess_user) or sess_user or "Administrator"

	if not check_rate_limit(f"referral_gen:{creator}", limit=30, window_secs=60):
		frappe.local.response["http_status_code"] = 429
		return {
			"status": "error",
			"message": "Too many referral code generation requests. Please wait a minute and try again.",
		}

	data = extract_request_data(kwargs)
	custom_code = (
		data.get("referral_code")
		or data.get("referal_code")
		or data.get("code")
		or kwargs.get("referral_code")
		or kwargs.get("referal_code")
		or kwargs.get("code")
		or ""
	)
	if not isinstance(custom_code, str):
		custom_code = str(custom_code or "")
	custom_code = custom_code.strip().upper()
	remarks = safe_str(data.get("remarks") or data.get("notes"))
	prefix = safe_str(data.get("prefix"), "CFR").upper()

	if custom_code:
		if not _CODE_PATTERN.fullmatch(custom_code):
			frappe.local.response["http_status_code"] = 400
			return {
				"status": "error",
				"message": "Invalid referral_code format. Use 4-32 uppercase letters, numbers, hyphens (-), or underscores (_).",
			}
		if frappe.db.exists("ConnectFest Referral Code", custom_code):
			frappe.local.response["http_status_code"] = 409
			return {
				"status": "error",
				"error_type": "duplicate_code",
				"message": f"Referral code '{custom_code}' already exists.",
			}
		doc = frappe.get_doc({
			"doctype": "ConnectFest Referral Code",
			"referral_code": custom_code,
			"status": "Active",
			"created_by_user": creator,
			"remarks": remarks,
		})
		doc.flags.ignore_permissions = True
		doc.insert()
		frappe.db.commit()
		frappe.local.response["http_status_code"] = 201
		return {
			"status": "success",
			"message": f"Referral code '{custom_code}' created successfully.",
			"referral_code": custom_code,
			"code_status": "Active",
			"created_by": creator,
			"remarks": remarks,
			"codes": [custom_code],
		}

	raw_count = data.get("count") if data.get("count") is not None else 1
	count = cint(raw_count)
	if count < 1 or count > 50:
		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": "count must be between 1 and 50.",
		}

	created_codes = []
	for _ in range(count):
		new_code = _generate_unique_code_string(prefix=prefix)
		doc = frappe.get_doc({
			"doctype": "ConnectFest Referral Code",
			"referral_code": new_code,
			"status": "Active",
			"created_by_user": creator,
			"remarks": remarks,
		})
		doc.flags.ignore_permissions = True
		doc.insert()
		created_codes.append(new_code)

	frappe.db.commit()
	frappe.local.response["http_status_code"] = 201
	return {
		"status": "success",
		"message": (
			f"Referral code '{created_codes[0]}' generated successfully."
			if len(created_codes) == 1
			else f"{len(created_codes)} referral codes generated successfully."
		),
		"referral_code": created_codes[0],
		"code_status": "Active",
		"created_by": creator,
		"remarks": remarks,
		"count": len(created_codes),
		"codes": created_codes,
	}


@handle_api_errors("ConnectFest Get Referral Codes Error")
def get_referral_codes(**kwargs):
	"""
	Lists all referral codes with filtering & pagination.
	Accessible by Super Admins and users granted 'ConnectFest Referral Admin' access.
	Optional filter: my_only=1 or created_by=<user>.
	"""
	from connectfest.services.auth import (
		_resolve_user_doc_name,
		check_admin_permission,
		is_admin_user,
		resolve_authenticated_session_user,
	)
	from connectfest.services.common import parse_boolean

	err = check_admin_permission("referral code view", **kwargs)
	if err:
		return err

	sess_user, _ = resolve_authenticated_session_user(**kwargs)
	caller = _resolve_user_doc_name(sess_user) or sess_user or ""
	super_admin = is_admin_user(caller)

	data = extract_request_data(kwargs)
	status_filter = safe_str(data.get("status")).capitalize()
	search = safe_str(data.get("search") or data.get("q")).lower()
	page = max(1, cint(data.get("page") or 1))
	raw_limit = data.get("limit") if data.get("limit") is not None else 50
	limit = 0 if str(raw_limit).lower() in ("all", "0") else min(500, max(1, cint(raw_limit)))
	has_del_cols = frappe.db.has_column("ConnectFest Referral Code", "is_deleted")
	include_deleted = parse_boolean(data.get("include_deleted", 0))
	raw_is_deleted = data.get("is_deleted")

	filters = {}
	if data.get("created_by"):
		filters["created_by_user"] = safe_str(data.get("created_by"))
	elif parse_boolean(data.get("my_only", 0)):
		filters["created_by_user"] = caller

	if status_filter in ("Active", "Used", "Disabled"):
		filters["status"] = status_filter

	if has_del_cols:
		if raw_is_deleted is not None and str(raw_is_deleted).strip() != "":
			filters["is_deleted"] = 1 if parse_boolean(raw_is_deleted) else 0
		elif not include_deleted:
			filters["is_deleted"] = 0

	query_fields = [
		"referral_code", "status", "created_by_user", "remarks",
		"used_by_user", "used_by_email", "used_by_mobile",
		"used_for_stall", "used_for_registration", "used_at", "creation",
	]
	if has_del_cols:
		query_fields.extend(["is_deleted", "deleted_by", "deleted_at"])

	rows = frappe.get_all(
		"ConnectFest Referral Code",
		filters=filters,
		fields=query_fields,
		order_by="creation desc",
		limit_page_length=0,
	)

	def _enrich_ref_rows(target_rows):
		reg_ids_local = [r.get("used_for_registration") for r in target_rows if r.get("status") == "Used" and r.get("used_for_registration")]
		reg_map_local = {}
		if reg_ids_local and frappe.db.table_exists("ConnectFest Registration"):
			for reg_row in frappe.get_all(
				"ConnectFest Registration",
				filters={"registration_id": ("in", list(set(reg_ids_local)))},
				fields=["registration_id", "company_name", "stall_category", "amount", "payment_mode", "payment_status", "full_name"],
				limit_page_length=0,
			):
				reg_map_local[reg_row.registration_id] = reg_row

		for r in target_rows:
			r["is_deleted"] = cint(r.get("is_deleted") or 0)
			r["deleted_by"] = r.get("deleted_by") or ""
			r["deleted_at"] = str(r.get("deleted_at") or "")
			if r.get("status") == "Used":
				reg_meta = reg_map_local.get(r.get("used_for_registration") or "", {})
				r["company_name"] = reg_meta.get("company_name") or ""
				r["stall_category"] = reg_meta.get("stall_category") or ""
				r["amount"] = 0.0
				r["payment_mode"] = reg_meta.get("payment_mode") or "Referral"
				r["payment_status"] = reg_meta.get("payment_status") or "Paid"

	_enrich_ref_rows(rows)

	def _filter_by_search(target_rows):
		if not search:
			return target_rows
		out = []
		for r in target_rows:
			hay = " ".join([
				str(r.get("referral_code") or ""),
				str(r.get("created_by_user") or ""),
				str(r.get("deleted_by") or ""),
				str(r.get("used_by_email") or ""),
				str(r.get("used_by_mobile") or ""),
				str(r.get("used_for_stall") or ""),
				str(r.get("remarks") or ""),
			]).lower()
			if search in hay:
				out.append(r)
		return out

	rows = _filter_by_search(rows)

	total = len(rows)
	active_cnt = sum(1 for r in rows if r.get("status") == "Active" and not r.get("is_deleted"))
	used_cnt = sum(1 for r in rows if r.get("status") == "Used")
	disabled_cnt = sum(1 for r in rows if r.get("status") == "Disabled" and not r.get("is_deleted"))

	deleted_rows = []
	if has_del_cols:
		if super_admin and not include_deleted and not (raw_is_deleted is not None and str(raw_is_deleted).strip() != ""):
			del_filters = {"is_deleted": 1}
			if data.get("created_by"):
				del_filters["created_by_user"] = safe_str(data.get("created_by"))
			elif parse_boolean(data.get("my_only", 0)):
				del_filters["created_by_user"] = caller
			deleted_rows = frappe.get_all(
				"ConnectFest Referral Code",
				filters=del_filters,
				fields=query_fields,
				order_by="deleted_at desc, modified desc",
				limit_page_length=0,
			)
			_enrich_ref_rows(deleted_rows)
			deleted_rows = _filter_by_search(deleted_rows)
			deleted_cnt = len(deleted_rows)
		else:
			deleted_cnt = sum(1 for r in rows if r.get("is_deleted"))
	else:
		deleted_cnt = 0

	if limit > 0:
		start = (page - 1) * limit
		paginated = rows[start : start + limit]
		total_pages = max(1, (total + limit - 1) // limit)
	else:
		paginated = rows
		total_pages = 1

	resp = {
		"status": "success",
		"summary": {
			"total": total,
			"active": active_cnt,
			"used": used_cnt,
			"disabled": disabled_cnt,
			"deleted": deleted_cnt,
			"page": page,
			"page_size": limit if limit > 0 else total,
			"total_pages": total_pages,
		},
		"referral_codes": paginated,
	}
	if super_admin and has_del_cols and not include_deleted and not (raw_is_deleted is not None and str(raw_is_deleted).strip() != ""):
		resp["deleted_referral_codes"] = deleted_rows
	return resp


@handle_api_errors("ConnectFest Update Referral Code Error")
def admin_delete_referral_code(**kwargs):
	"""
	Deletes, disables, or enables single or multiple unused referral codes (or select_all=1 for all unused codes).
	Used referral codes cannot be deleted or modified to preserve booking audit integrity.
	"""
	from connectfest.services.auth import (
		_resolve_user_doc_name,
		check_admin_permission,
		resolve_authenticated_session_user,
	)
	from connectfest.services.common import parse_boolean

	err = check_admin_permission("referral code generation", **kwargs)
	if err:
		return err

	sess_user, _ = resolve_authenticated_session_user(**kwargs)
	caller = _resolve_user_doc_name(sess_user) or sess_user or ""
	has_del_cols = frappe.db.has_column("ConnectFest Referral Code", "is_deleted")

	data = extract_request_data(kwargs)
	action = safe_str(data.get("action"), "delete").lower()
	if action not in ("delete", "disable", "enable"):
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "Invalid action. Use 'delete', 'disable', or 'enable'."}

	is_select_all = any(
		parse_boolean(data.get(k)) or str(data.get(k) or "").strip().lower() in ("all", "select_all", "delete_all")
		for k in ("select_all", "delete_all", "all")
	)

	raw_list = (
		data.get("referral_codes")
		or data.get("referal_codes")
		or data.get("codes")
		or kwargs.get("referral_codes")
		or kwargs.get("codes")
	)
	raw_single = (
		data.get("referral_code")
		or data.get("referal_code")
		or data.get("code")
		or kwargs.get("referral_code")
		or kwargs.get("code")
		or ""
	)

	target_codes = []
	if is_select_all:
		all_filters = {"status": ("!=", "Used")}
		if has_del_cols:
			all_filters["is_deleted"] = 0
		target_codes = frappe.get_all("ConnectFest Referral Code", filters=all_filters, pluck="name")
		if not target_codes:
			return {
				"status": "success",
				"message": "No unused referral codes found to update.",
				"deleted_count": 0,
				"deleted_codes": [],
				"skipped_used": [],
				"not_found": [],
			}
	elif raw_list:
		items = raw_list if isinstance(raw_list, (list, tuple)) else str(raw_list).split(",")
		for item in items:
			c = str(item or "").strip().upper()
			if c and c not in target_codes:
				target_codes.append(c)
	elif raw_single:
		items = raw_single if isinstance(raw_single, (list, tuple)) else str(raw_single).split(",")
		for item in items:
			c = str(item or "").strip().upper()
			if c and c not in target_codes:
				target_codes.append(c)

	if not target_codes:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "referral_code, referral_codes list, or select_all=1 is required."}

	is_single = (len(target_codes) == 1) and not is_select_all and not raw_list and "," not in str(raw_single or "")

	updated_codes = []
	skipped_used = []
	forbidden_codes = []
	not_found = []

	for code in target_codes:
		if not frappe.db.exists("ConnectFest Referral Code", code):
			if is_single:
				frappe.local.response["http_status_code"] = 404
				return {"status": "error", "message": "Referral code not found."}
			not_found.append(code)
			continue

		doc = frappe.get_doc("ConnectFest Referral Code", code)
		if has_del_cols and cint(getattr(doc, "is_deleted", 0)) == 1:
			if is_single:
				frappe.local.response["http_status_code"] = 404
				return {"status": "error", "message": "Referral code not found or has already been deleted."}
			not_found.append(code)
			continue

		if doc.status == "Used":
			if is_single:
				frappe.local.response["http_status_code"] = 409
				return {
					"status": "error",
					"error_type": "already_used",
					"message": f"Referral code '{code}' has already been used for stall '{doc.used_for_stall}' and cannot be deleted or modified.",
				}
			skipped_used.append(code)
			continue

		if action == "disable":
			doc.status = "Disabled"
			doc.flags.ignore_permissions = True
			doc.save(ignore_permissions=True)
		elif action == "enable":
			doc.status = "Active"
			doc.flags.ignore_permissions = True
			doc.save(ignore_permissions=True)
		else:
			now_str = now_datetime().strftime("%Y-%m-%d %H:%M:%S")
			doc.status = "Disabled"
			if has_del_cols:
				doc.is_deleted = 1
				doc.deleted_by = caller
				doc.deleted_at = now_str
			doc.flags.ignore_permissions = True
			doc.save(ignore_permissions=True)
		updated_codes.append(code)

	frappe.db.commit()

	if is_single and updated_codes:
		code = updated_codes[0]
		if action == "disable":
			return {"status": "success", "message": f"Referral code '{code}' disabled.", "referral_code": code, "code_status": "Disabled"}
		elif action == "enable":
			return {"status": "success", "message": f"Referral code '{code}' enabled.", "referral_code": code, "code_status": "Active"}
		return {
			"status": "success",
			"message": f"Referral code '{code}' deleted.",
			"referral_code": code,
			"deleted": True,
			"is_deleted": 1,
			"deleted_by": caller,
		}

	verb = "disabled" if action == "disable" else ("enabled" if action == "enable" else "deleted")
	resp = {
		"status": "success",
		"message": f"Successfully {verb} {len(updated_codes)} referral code(s).",
		"action": action,
		"deleted_count": len(updated_codes) if action == "delete" else 0,
		"updated_count": len(updated_codes),
		"deleted_codes": updated_codes if action == "delete" else [],
		"updated_codes": updated_codes,
		"skipped_used": skipped_used,
		"forbidden_codes": forbidden_codes,
		"not_found": not_found,
	}
	if action == "delete":
		resp["deleted_by"] = caller
	return resp


@handle_api_errors("ConnectFest Update Referral Code Error")
def update_referral_code(**kwargs):
	"""
	Updates remarks (and optionally Active/Disabled status for unused codes) on single or multiple referral codes.
	Used codes can have their remarks updated for audit notes, but their Used status cannot be changed.
	"""
	from frappe.utils import strip_html
	from connectfest.services.auth import check_admin_permission

	err = check_admin_permission("referral code generation", **kwargs)
	if err:
		return err

	has_del_cols = frappe.db.has_column("ConnectFest Referral Code", "is_deleted")

	data = extract_request_data(kwargs)
	raw_list = (
		data.get("referral_codes")
		or data.get("referal_codes")
		or data.get("codes")
		or kwargs.get("referral_codes")
		or kwargs.get("codes")
	)
	raw_single = (
		data.get("referral_code")
		or data.get("referal_code")
		or data.get("code")
		or kwargs.get("referral_code")
		or kwargs.get("code")
		or ""
	)

	target_codes = []
	if raw_list:
		items = raw_list if isinstance(raw_list, (list, tuple)) else str(raw_list).split(",")
		for item in items:
			c = str(item or "").strip().upper()
			if c and c not in target_codes:
				target_codes.append(c)
	elif raw_single:
		items = raw_single if isinstance(raw_single, (list, tuple)) else str(raw_single).split(",")
		for item in items:
			c = str(item or "").strip().upper()
			if c and c not in target_codes:
				target_codes.append(c)

	if not target_codes:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "referral_code (or referral_codes list) is required."}

	has_remarks = ("remarks" in data) or ("notes" in data) or (kwargs.get("remarks") is not None)
	new_remarks = strip_html(str(data.get("remarks") if "remarks" in data else (data.get("notes") if "notes" in data else (kwargs.get("remarks") or "")))).strip()[:1000] if has_remarks else None

	raw_status = safe_str(data.get("status") or kwargs.get("status")).capitalize()
	if raw_status and raw_status not in ("Active", "Disabled"):
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "status must be 'Active' or 'Disabled'."}

	if not has_remarks and not raw_status:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "remarks or status is required to update."}

	is_single = (len(target_codes) == 1) and not raw_list and "," not in str(raw_single or "")
	updated = []
	forbidden_codes = []
	not_found = []

	for code in target_codes:
		if not frappe.db.exists("ConnectFest Referral Code", code):
			if is_single:
				frappe.local.response["http_status_code"] = 404
				return {"status": "error", "message": "Referral code not found."}
			not_found.append(code)
			continue

		doc = frappe.get_doc("ConnectFest Referral Code", code)
		if has_del_cols and cint(getattr(doc, "is_deleted", 0)) == 1:
			if is_single:
				frappe.local.response["http_status_code"] = 404
				return {"status": "error", "message": "Referral code not found or has already been deleted."}
			not_found.append(code)
			continue

		if raw_status and doc.status == "Used":
			if is_single:
				frappe.local.response["http_status_code"] = 409
				return {
					"status": "error",
					"error_type": "already_used",
					"message": f"Referral code '{code}' has already been used for stall '{doc.used_for_stall}' and its status cannot be changed.",
				}
			forbidden_codes.append(code)
			continue

		if has_remarks:
			doc.remarks = new_remarks
		if raw_status:
			doc.status = raw_status
		doc.flags.ignore_permissions = True
		doc.save(ignore_permissions=True)
		updated.append({
			"referral_code": doc.referral_code,
			"code_status": doc.status,
			"remarks": doc.remarks or "",
		})

	frappe.db.commit()

	if is_single and updated:
		return {
			"status": "success",
			"message": f"Referral code '{updated[0]['referral_code']}' updated successfully.",
			**updated[0],
		}

	return {
		"status": "success",
		"message": f"Updated {len(updated)} referral code(s).",
		"updated_count": len(updated),
		"updated_codes": updated,
		"forbidden_codes": forbidden_codes,
		"not_found": not_found,
	}


@handle_api_errors("ConnectFest Get Referral Bookings Error")
def get_referral_bookings(**kwargs):
	"""
	Lists all users/exhibitors who booked & confirmed a stall using a referral code (₹0 Free Referral Payment).
	Accessible by Super Admins and users granted 'ConnectFest Referral Admin' access.
	"""
	from connectfest.services.auth import (
		_resolve_user_doc_name,
		check_admin_permission,
		resolve_authenticated_session_user,
	)
	from connectfest.services.common import parse_boolean

	err = check_admin_permission("referral code view", **kwargs)
	if err:
		return err

	sess_user, _ = resolve_authenticated_session_user(**kwargs)
	caller = _resolve_user_doc_name(sess_user) or sess_user or ""

	data = extract_request_data(kwargs)
	search = safe_str(data.get("search") or data.get("q")).lower()
	page = max(1, cint(data.get("page") or 1))
	raw_limit = data.get("limit") if data.get("limit") is not None else 50
	limit = 0 if str(raw_limit).lower() in ("all", "0") else min(500, max(1, cint(raw_limit)))

	filters = {"status": "Used"}
	if data.get("created_by"):
		filters["created_by_user"] = safe_str(data.get("created_by"))
	elif parse_boolean(data.get("my_only", 0)):
		filters["created_by_user"] = caller

	used_codes = frappe.get_all(
		"ConnectFest Referral Code",
		filters=filters,
		fields=[
			"referral_code", "created_by_user", "remarks",
			"used_by_user", "used_by_email", "used_by_mobile",
			"used_for_stall", "used_for_registration", "used_at",
		],
		order_by="used_at desc, creation desc",
		limit_page_length=0,
	)

	reg_ids = [r.get("used_for_registration") for r in used_codes if r.get("used_for_registration")]
	reg_map = {}
	if reg_ids and frappe.db.table_exists("ConnectFest Registration"):
		for reg_row in frappe.get_all(
			"ConnectFest Registration",
			filters={"registration_id": ("in", list(set(reg_ids)))},
			fields=[
				"registration_id", "full_name", "company_name", "email", "mobile_no",
				"stall_number", "stall_category", "amount", "payment_mode", "payment_status",
				"payment_date", "pass_code",
			],
			limit_page_length=0,
		):
			reg_map[reg_row.registration_id] = reg_row

	bookings = []
	for r in used_codes:
		reg_id = r.get("used_for_registration") or ""
		reg_meta = reg_map.get(reg_id, {})
		entry = {
			"referral_code": r.get("referral_code"),
			"registration_id": reg_id,
			"full_name": reg_meta.get("full_name") or r.get("used_by_user") or "",
			"company_name": reg_meta.get("company_name") or "",
			"email": reg_meta.get("email") or r.get("used_by_email") or "",
			"mobile_no": reg_meta.get("mobile_no") or r.get("used_by_mobile") or "",
			"stall_number": reg_meta.get("stall_number") or r.get("used_for_stall") or "",
			"stall_category": reg_meta.get("stall_category") or "",
			"amount": 0.0,
			"payment_mode": reg_meta.get("payment_mode") or "Referral",
			"payment_status": reg_meta.get("payment_status") or "Paid",
			"pass_code": reg_meta.get("pass_code") or "",
			"used_at": str(r.get("used_at") or reg_meta.get("payment_date") or ""),
			"created_by_user": r.get("created_by_user") or "",
			"remarks": r.get("remarks") or "",
		}
		if search:
			hay = " ".join(str(v or "") for v in entry.values()).lower()
			if search not in hay:
				continue
		bookings.append(entry)

	total = len(bookings)
	if limit > 0:
		start = (page - 1) * limit
		paginated = bookings[start : start + limit]
		total_pages = max(1, (total + limit - 1) // limit)
	else:
		paginated = bookings
		total_pages = 1

	return {
		"status": "success",
		"total_referral_bookings": total,
		"summary": {
			"total": total,
			"page": page,
			"page_size": limit if limit > 0 else total,
			"total_pages": total_pages,
		},
		"referral_bookings": paginated,
	}


def check_referral_code_eligibility(raw_code, user_email="", user_mobile="", exclude_reg_id="", enforce_rate_limit=True):
	"""
	Validates referral code format, Active status, and 1-per-user limit (without consuming it).
	Returns (is_valid: bool, clean_code: str, error_dict_or_None: dict|None).
	"""
	req_ip = getattr(frappe.local, "request_ip", None) or "unknown"
	rate_subject = f"{req_ip}:{(user_email or user_mobile or 'anon').lower()}"
	if enforce_rate_limit and not check_rate_limit(f"referral_chk:{rate_subject}", limit=12, window_secs=60):
		frappe.local.response["http_status_code"] = 429
		return False, "", {
			"status": "error",
			"error_type": "rate_limited",
			"message": "Too many referral code attempts. Please wait a minute and try again.",
		}

	code = str(raw_code or "").strip().upper()
	if not code or not _CODE_PATTERN.fullmatch(code):
		frappe.local.response["http_status_code"] = 400
		return False, code, {
			"status": "error",
			"error_type": "invalid_referral_code",
			"message": "Invalid referral code.",
		}

	if not frappe.db.table_exists("ConnectFest Referral Code") or not frappe.db.exists("ConnectFest Referral Code", code):
		frappe.local.response["http_status_code"] = 404
		return False, code, {
			"status": "error",
			"error_type": "invalid_referral_code",
			"message": "Invalid referral code.",
		}

	has_del_cols = frappe.db.has_column("ConnectFest Referral Code", "is_deleted")
	fetch_fields = ["referral_code", "status", "used_for_stall"]
	if has_del_cols:
		fetch_fields.append("is_deleted")
	ref_row = frappe.db.get_value(
		"ConnectFest Referral Code",
		code,
		fetch_fields,
		as_dict=True,
	)
	if not ref_row or (has_del_cols and cint(ref_row.get("is_deleted")) == 1):
		frappe.local.response["http_status_code"] = 404
		return False, code, {
			"status": "error",
			"error_type": "invalid_referral_code",
			"message": "Invalid referral code.",
		}
	if ref_row.status == "Disabled":
		frappe.local.response["http_status_code"] = 400
		return False, code, {
			"status": "error",
			"error_type": "referral_disabled",
			"message": "This referral code is inactive or disabled.",
		}

	if ref_row.status == "Used":
		frappe.local.response["http_status_code"] = 409
		return False, code, {
			"status": "error",
			"error_type": "referral_already_used",
			"message": "This referral code has already been used for a stall! One referral code can only be used for one stall.",
		}

	if user_email or user_mobile:
		already_used, prev_info = _has_user_used_referral(user_email, user_mobile, exclude_reg_id=exclude_reg_id)
		if already_used:
			frappe.local.response["http_status_code"] = 409
			return False, code, {
				"status": "error",
				"error_type": "referral_limit_exceeded",
				"message": "You have already used a referral code once! Each user can only use a referral code once.",
			}

	return True, code, None


@handle_api_errors("ConnectFest Validate Referral Code Error")
def validate_referral_code(**kwargs):
	"""
	Public / Exhibitor endpoint to verify a referral code before registering or booking a stall.
	Rate-limited by IP + identity to prevent code guessing.
	"""
	from connectfest.services.auth import resolve_authenticated_session_user

	data = extract_request_data(kwargs)
	sess_user, _ = resolve_authenticated_session_user(**kwargs)
	is_logged_in = bool(sess_user and sess_user != "Guest")

	raw_code = extract_referral_code_from_data(data, kwargs) or safe_str(data.get("code") or kwargs.get("code")).upper()
	user_email = sess_user if is_logged_in else safe_str(data.get("email") or data.get("user_email") or kwargs.get("email")).lower()
	user_mob = (
		(
			frappe.db.get_value("User", sess_user, "mobile_no")
			or frappe.db.get_value("User", sess_user, "phone")
			or frappe.db.get_value("ConnectFest Registration", {"email": sess_user}, "mobile_no")
		)
		if is_logged_in
		else safe_str(data.get("mobile_no") or data.get("phone") or data.get("mobile") or kwargs.get("mobile_no"))
	) or ""

	is_ok, code, err_resp = check_referral_code_eligibility(raw_code, user_email=user_email, user_mobile=user_mob)
	if not is_ok:
		return err_resp

	return {
		"status": "success",
		"valid": True,
		"referral_code": code,
		"discount_percent": 100.0,
		"payable_amount": 0.0,
		"is_free": True,
		"message": f"Referral code '{code}' is valid! Your stall booking will be 100% FREE.",
	}


@handle_api_errors("ConnectFest Apply Referral Code Error")
def apply_referral_code(registration_id=None, stall_number=None, referral_code=None, **kwargs):
	"""
	Atomically redeems a single-use referral code for 100% FREE stall booking:
	- Requires authenticated user who owns the registration (anti-IDOR)
	- Enforces 1 referral code = 1 stall ONLY (row-level SELECT ... FOR UPDATE)
	- Enforces 1 user = 1 referral code ONLY (once per user)
	- Enforces 1 user = 1 stall ONLY for normal users
	- Enforces CNR stall restriction and active stall hold protection
	- Marks stall Booked, registration Paid (amount=0, payment_mode='Referral'), generates pass & badge, and sends notifications.
	"""
	from connectfest.services.auth import (
		has_module_access,
		is_admin_user,
		resolve_authenticated_session_user,
	)
	from connectfest.services.bni_members import is_crn_bni_restriction_enabled, is_valid_bni_member
	from connectfest.services.stalls import check_stall_hold_in_redis, invalidate_stalls_cache

	data = extract_request_data(kwargs)
	is_internal = bool(kwargs.get("_internal_verified_user"))
	if is_internal:
		sess_user = kwargs.get("_internal_verified_user")
	else:
		sess_user, _ = resolve_authenticated_session_user(**kwargs)

	if not sess_user or sess_user == "Guest":
		frappe.local.response["http_status_code"] = 401
		return {
			"status": "unauthorized",
			"message": "Login required to use a referral code for stall booking.",
		}

	raw_code = (
		(referral_code if isinstance(referral_code, str) else "")
		or extract_referral_code_from_data(data, kwargs)
		or safe_str(data.get("code") or kwargs.get("code"))
	).strip().upper()

	reg_id = safe_str(registration_id or data.get("registration_id"))
	stall_num = safe_str(stall_number or data.get("stall_number") or data.get("stall_numbers") or data.get("stall_no")).upper()

	if not reg_id and sess_user:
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

	if not reg_id:
		if frappe.db.exists("ConnectFest Visitor Registration", {"email": sess_user}):
			frappe.local.response["http_status_code"] = 403
			return {
				"status": "forbidden",
				"message": "Visitors cannot book exhibitor stalls. Please register as an Exhibitor first.",
			}
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "Exhibitor registration_id is required. Please register or select a stall first."}

	reg_name = None
	if frappe.db.exists("ConnectFest Registration", reg_id):
		reg_name = reg_id
	else:
		reg_name = frappe.db.get_value("ConnectFest Registration", {"registration_id": reg_id}, "name")

	if not reg_name:
		frappe.local.response["http_status_code"] = 404
		return {"status": "error", "message": f"Stall registration '{reg_id}' not found."}

	reg_doc = frappe.get_doc("ConnectFest Registration", reg_name)
	actual_reg_id = reg_doc.registration_id or reg_doc.name
	rec_email = (reg_doc.email or "").strip().lower()
	rec_mob = (reg_doc.mobile_no or "").strip()

	# Anti-IDOR ownership check
	is_adm = is_admin_user(sess_user) or has_module_access(sess_user, "stall")
	if not is_adm:
		sess_lower = sess_user.strip().lower()
		user_phone = (frappe.db.get_value("User", sess_user, "phone") or frappe.db.get_value("User", sess_user, "mobile_no") or "").strip()
		if rec_email != sess_lower and (not user_phone or user_phone != rec_mob):
			frappe.local.response["http_status_code"] = 403
			return {"status": "forbidden", "message": "Access Denied: You cannot redeem a referral code on another attendee's registration."}

	if reg_doc.payment_status == "Paid":
		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": f"Registration '{actual_reg_id}' is already Paid & Confirmed (Stall: {reg_doc.stall_number}).",
		}

	# Enforce 1-stall-per-user for normal users
	if not is_adm:
		other_paid = frappe.db.sql(
			"""
			SELECT stall_number FROM `tabConnectFest Registration`
			WHERE name != %(cur)s
			  AND payment_status = 'Paid'
			  AND stall_number IS NOT NULL AND stall_number != ''
			  AND (LOWER(TRIM(email)) = %(em)s OR (%(mob)s != '' AND mobile_no = %(mob)s))
			LIMIT 1
			""",
			{"cur": reg_doc.name, "em": rec_email, "mob": rec_mob},
			as_dict=True,
		)
		if other_paid:
			frappe.local.response["http_status_code"] = 400
			return {
				"status": "error",
				"message": f"One user can only book one stall! You have already booked stall '{other_paid[0].stall_number}'.",
			}

	stall_num = stall_num or safe_str(reg_doc.stall_number).upper()
	if not stall_num:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "Stall Number (stall_number) is mandatory to book with a referral code."}

	if not frappe.db.exists("ConnectFest Stall", stall_num):
		frappe.local.response["http_status_code"] = 404
		return {"status": "error", "message": f"Stall '{stall_num}' does not exist in ConnectFest inventory."}

	# Pre-lock eligibility check (includes rate limiting)
	is_ok, code, err_resp = check_referral_code_eligibility(
		raw_code,
		user_email=rec_email,
		user_mobile=rec_mob,
		exclude_reg_id=actual_reg_id,
		enforce_rate_limit=True,
	)
	if not is_ok:
		return err_resp

	stall_doc = frappe.get_doc("ConnectFest Stall", stall_num)

	# Respect CNR-only stall restriction
	should_check_cnr = is_crn_bni_restriction_enabled() or cint(getattr(stall_doc, "crn", 0)) == 1
	if should_check_cnr and not is_adm:
		is_cnr_ok, _ = is_valid_bni_member(mobile_no=rec_mob, email=rec_email, name=reg_doc.full_name)
		if not is_cnr_ok and not cint(getattr(reg_doc, "is_cnr_member", 0)):
			frappe.local.response["http_status_code"] = 403
			return {
				"status": "forbidden",
				"message": f"Stall '{stall_num}' is reserved for verified BNI CNR Members only.",
			}

	# Check stall availability & active hold by another user
	if stall_doc.status == "Booked" and stall_doc.booked_by_registration != actual_reg_id:
		frappe.local.response["http_status_code"] = 409
		return {"status": "error", "error_type": "already_booked", "message": f"Stall '{stall_num}' is already booked."}

	if (stall_doc.is_blocked_by_admin or stall_doc.status == "Blocked") and not is_adm:
		b_em = (getattr(stall_doc, "booked_by_email", "") or "").strip().lower()
		b_mob = (getattr(stall_doc, "booked_by_mobile", "") or "").strip()
		if (not b_em or b_em != rec_email) and (not b_mob or b_mob != rec_mob):
			frappe.local.response["http_status_code"] = 403
			return {"status": "error", "error_type": "already_blocked", "message": f"Stall '{stall_num}' is blocked by administration."}

	hold_info = check_stall_hold_in_redis(stall_num, stall_doc)
	if hold_info.get("is_held"):
		held_data = hold_info.get("data") or {}
		held_reg = held_data.get("registration") or getattr(stall_doc, "booked_by_registration", None)
		held_em = (held_data.get("email") or getattr(stall_doc, "booked_by_email", "") or "").strip().lower()
		held_mob = (held_data.get("mobile") or getattr(stall_doc, "booked_by_mobile", "") or "").strip()
		same_holder = (
			(held_reg and held_reg == actual_reg_id)
			or (held_em and rec_email and held_em == rec_email)
			or (held_mob and rec_mob and held_mob == rec_mob)
		)
		if not same_holder:
			frappe.local.response["http_status_code"] = 409
			return {
				"status": "error",
				"error_type": "on_hold",
				"message": f"Stall '{stall_num}' is currently on HOLD by another attendee completing checkout.",
			}

	# ATOMIC DB ROW LOCKS (prevents race-condition double redemption of code or stall)
	has_del_cols = frappe.db.has_column("ConnectFest Referral Code", "is_deleted")
	lock_del_sql = " AND IFNULL(is_deleted, 0) = 0" if has_del_cols else ""
	locked_ref = frappe.db.sql(
		f"SELECT name, status FROM `tabConnectFest Referral Code` WHERE name = %s{lock_del_sql} FOR UPDATE",
		(code,),
		as_dict=True,
	)
	if not locked_ref or locked_ref[0].status != "Active":
		frappe.local.response["http_status_code"] = 409
		return {
			"status": "error",
			"error_type": "referral_already_used",
			"message": "This referral code has already been used for a stall! One referral code can only be used for one stall.",
		}

	already_used_now, _ = _has_user_used_referral(rec_email, rec_mob, exclude_reg_id=actual_reg_id)
	if already_used_now:
		frappe.local.response["http_status_code"] = 409
		return {
			"status": "error",
			"error_type": "referral_limit_exceeded",
			"message": "You have already used a referral code once! Each user can only use a referral code once.",
		}

	locked_stall = frappe.db.sql(
		"SELECT name, status, booked_by_registration FROM `tabConnectFest Stall` WHERE name = %s FOR UPDATE",
		(stall_num,),
		as_dict=True,
	)
	if not locked_stall or (locked_stall[0].status == "Booked" and locked_stall[0].booked_by_registration != actual_reg_id):
		frappe.local.response["http_status_code"] = 409
		return {"status": "error", "error_type": "already_booked", "message": f"Stall '{stall_num}' was just booked by another user."}

	now_str = now_datetime().strftime("%Y-%m-%d %H:%M:%S")
	tier = stall_doc.tier or "Regular"
	ref_pay_id = f"FREE-REF-{code}"

	# 1. Mark Referral Code as Used via Frappe DocType ORM
	ref_doc = frappe.get_doc("ConnectFest Referral Code", code)
	ref_doc.status = "Used"
	ref_doc.used_by_user = reg_doc.full_name
	ref_doc.used_by_email = rec_email
	ref_doc.used_by_mobile = rec_mob
	ref_doc.used_for_stall = stall_num
	ref_doc.used_for_registration = actual_reg_id
	ref_doc.used_at = now_str
	ref_doc.flags.ignore_permissions = True
	ref_doc.save(ignore_permissions=True)

	# 2. Confirm Registration as Paid (Free = 0.0 via Referral)
	reg_doc.stall_number = stall_num
	reg_doc.stall_category = tier
	reg_doc.amount = 0.0
	reg_doc.payment_status = "Paid"
	reg_doc.payment_mode = "Referral"
	if hasattr(reg_doc, "referral_code") or frappe.db.has_column("ConnectFest Registration", "referral_code"):
		reg_doc.referral_code = code
	reg_doc.status = "Registered"
	reg_doc.razorpay_order_id = f"REFERRAL-{code}"
	reg_doc.razorpay_payment_id = ref_pay_id
	reg_doc.razorpay_signature = "referral_verified"
	reg_doc.payment_date = now_str
	if not getattr(reg_doc, "pass_code", None) or str(reg_doc.pass_code).startswith("CF-2611-"):
		reg_doc.pass_code = generate_secure_pass_code("CF")
	reg_doc.qr_payload = reg_doc.pass_code
	if getattr(reg_doc, "pass_2_name", None) and str(reg_doc.pass_2_name).strip():
		if not getattr(reg_doc, "pass_2_pass_code", None) or str(reg_doc.pass_2_pass_code).startswith("CF-2611-") or str(reg_doc.pass_2_pass_code).endswith("-P2"):
			reg_doc.pass_2_pass_code = generate_secure_pass_code("CF")
		reg_doc.pass_2_qr_payload = reg_doc.pass_2_pass_code
	reg_doc.flags.ignore_permissions = True
	reg_doc.save(ignore_permissions=True)

	# 3. Mark Stall as Booked
	stall_doc.reload()
	stall_doc.status = "Booked"
	if hasattr(stall_doc, "payment_mode") or frappe.db.has_column("ConnectFest Stall", "payment_mode"):
		stall_doc.payment_mode = "Referral"
	stall_doc.booked_by_registration = actual_reg_id
	stall_doc.booked_by_name = reg_doc.full_name
	stall_doc.booked_by_company = reg_doc.company_name
	stall_doc.booked_by_email = rec_email
	stall_doc.booked_by_mobile = rec_mob
	stall_doc.hold_token = ""
	stall_doc.hold_expires_at = None
	stall_doc.is_blocked_by_admin = 0
	stall_doc.blocked_reason = None
	stall_doc.flags.ignore_permissions = True
	stall_doc.save(ignore_permissions=True)

	frappe.db.commit()
	invalidate_stalls_cache()

	try:
		cache = frappe.cache()
		cache.delete(cache.make_key(f"{STALL_LOCK_PREFIX}{stall_num}"))
		cache.delete(cache.make_key(f"{STALL_CACHE_PREFIX}{actual_reg_id}"))
	except Exception:
		pass

	try:
		from connectfest.services.realtime import broadcast_stall_update
		broadcast_stall_update(stall_num, "Booked", {
			"booked_by_registration": actual_reg_id,
			"booked_by_name": reg_doc.full_name,
			"booked_by_company": reg_doc.company_name,
			"payment_mode": "Referral",
		})
	except Exception:
		pass

	# 4. Dispatch confirmation Email + WATI WhatsApp asynchronously
	try:
		from connectfest.services.payments import _dispatch_confirmation_notifications, _notification_executor
		site_name = getattr(getattr(frappe, "local", None), "site", "connectfest.localhost") or "connectfest.localhost"
		_notification_executor.submit(
			_dispatch_confirmation_notifications,
			site_name,
			actual_reg_id,
			stall_num,
			"Referral",
			ref_pay_id,
			now_str,
		)
	except Exception:
		pass

	return {
		"status": "success",
		"action": "booked_via_referral",
		"is_free": True,
		"skip_payment": True,
		"next_action": "view_badge",
		"message": f"Referral code '{code}' applied! Stall '{stall_num}' is booked for FREE and confirmed.",
		"registration_id": actual_reg_id,
		"stall_number": stall_num,
		"stall_category": tier,
		"amount": 0.0,
		"discount_percent": 100.0,
		"referral_code": code,
		"payment_mode": "Referral",
		"payment_status": "Paid",
		"booking_status": "Confirmed",
		"receipt_reference": ref_pay_id,
		"payment_date": now_str,
		"pass_code": reg_doc.pass_code,
		"exhibitor_pass_url": format_full_url(getattr(reg_doc, "exhibitor_pass_url", "") or ""),
	}
