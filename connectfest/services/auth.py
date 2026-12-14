import json
import secrets
import urllib.parse
import frappe
import frappe.auth
from frappe.auth import LoginManager
from frappe.utils import flt, cint, now_datetime
from connectfest.services.common import extract_request_data, handle_api_errors, format_full_url, log_and_return_error

OTP_CACHE_PREFIX = "connectfest:otp:"
TOKEN_CACHE_PREFIX = "connectfest:token:"
TOKEN_EXPIRY_SECONDS = 30 * 86400  # 30 days


def ensure_frappe_user(email, full_name, mobile_no=None, role="Website User"):
	"""
	Ensures a Frappe User exists for visitors and exhibitors so they can log in.
	Safely handles unique key constraints on mobile_no.
	"""
	if not email or "@" not in email:
		return None
	clean_email = email.strip().lower()
	clean_mob = (mobile_no or "").strip()
	try:
		if not frappe.db.exists("User", clean_email):
			# Handle unique mobile_no constraint in tabUser
			mob_for_user = clean_mob
			phone_for_user = clean_mob
			if clean_mob:
				existing_user_with_mob = frappe.db.get_value("User", {"mobile_no": clean_mob}, "name") or frappe.db.get_value("User", {"phone": clean_mob}, "name")
				if existing_user_with_mob and existing_user_with_mob != clean_email:
					# Check if old user has an active ConnectFest registration with this mobile
					has_reg = (
						frappe.db.exists("ConnectFest Registration", {"email": existing_user_with_mob})
						or frappe.db.exists("ConnectFest Visitor Registration", {"email": existing_user_with_mob})
						or frappe.db.exists("ConnectFest BNI Event Registration", {"email": existing_user_with_mob})
					)
					if not has_reg:
						# Stale / test user has this mobile; release it
						frappe.db.set_value("User", existing_user_with_mob, "mobile_no", None)
						frappe.db.set_value("User", existing_user_with_mob, "phone", None)
						frappe.db.commit()
					else:
						# Another active user already owns this mobile! Never assign to a different email
						mob_for_user = ""
						phone_for_user = ""

			# Ensure role exists in tabRole via direct SQL (never fails, zero negative caching issues)
			if role:
				try:
					frappe.db.sql("""
						INSERT IGNORE INTO `tabRole` 
						(name, role_name, desk_access, is_custom, disabled, creation, modified, modified_by, owner) 
						VALUES (%s, %s, 0, 0, 0, NOW(), NOW(), 'Administrator', 'Administrator')
					""", (role, role))
					frappe.db.commit()
					frappe.clear_cache(doctype="Role")
				except Exception:
					pass

			clean_fn = (full_name or "").strip()
			if not clean_fn or "@" in clean_fn:
				clean_fn = clean_email.split("@")[0].replace(".", " ").replace("_", " ").title()
			names = clean_fn.split(" ", 1)
			first_name = names[0]
			last_name = names[1] if len(names) > 1 else ""
			# Insert User without child roles (bypasses child LinkValidationError 100%)
			user = frappe.get_doc({
				"doctype": "User",
				"email": clean_email,
				"username": clean_email,
				"first_name": first_name,
				"last_name": last_name,
				"full_name": clean_fn,
				"phone": phone_for_user,
				"mobile_no": mob_for_user or "",
				"enabled": 1,
				"send_welcome_email": 0,
				"user_type": "Website User",
				"roles": [],
			})
			user.flags.ignore_permissions = True
			user.flags.ignore_password_policy = True
			user.flags.ignore_validate = True
			user.flags.ignore_links = True
			user.on_update = lambda *args, **kwargs: None
			orig_in_import = getattr(frappe.flags, "in_import", False)
			frappe.flags.in_import = True
			import time, random
			inserted = False
			last_err = None
			try:
				for attempt in range(5):
					try:
						user.insert(ignore_if_duplicate=True)
						frappe.db.commit()
						inserted = True
						break
					except Exception as insert_err:
						last_err = insert_err
						err_str = str(insert_err)
						if "1213" in err_str or "Deadlock" in err_str or "Lock wait timeout" in err_str:
							time.sleep(random.uniform(0.05, 0.15) * (attempt + 1))
							continue
						elif "mobile_no" in err_str:
							user.mobile_no = ""
							try:
								user.insert(ignore_if_duplicate=True)
								frappe.db.commit()
								inserted = True
								break
							except Exception:
								pass
						else:
							raise insert_err
				if not inserted and last_err:
					raise last_err
			finally:
				frappe.flags.in_import = orig_in_import

			if role and inserted:
				try:
					has_r = bool(frappe.db.sql("SELECT name FROM `tabHas Role` WHERE parent = %s AND role = %s LIMIT 1", (clean_email, role)))
					if not has_r:
						frappe.db.sql("""
							INSERT INTO `tabHas Role` 
							(name, role, parent, parenttype, parentfield, creation, modified, modified_by, owner, docstatus, idx)
							VALUES (%s, %s, %s, 'User', 'roles', NOW(), NOW(), 'Administrator', 'Administrator', 0, 0)
						""", (frappe.generate_hash(length=10), role, clean_email))
						frappe.db.commit()
						frappe.clear_cache(user=clean_email)
				except Exception:
					pass

			return user.name
		else:
			# User already exists - check if already enabled, phone matches, and full_name is set properly
			user_vals = frappe.db.get_value("User", clean_email, ["enabled", "phone", "mobile_no", "full_name"], as_dict=True)
			if user_vals:
				needs_enable = not user_vals.get("enabled")
				needs_phone = bool(clean_mob and not user_vals.get("phone"))
				needs_mob = bool(clean_mob and not user_vals.get("mobile_no"))
				curr_fn = (user_vals.get("full_name") or "").strip()
				clean_fn = (full_name or "").strip()
				needs_name = False
				if clean_fn and "@" not in clean_fn:
					if not curr_fn or "@" in curr_fn or curr_fn != clean_fn:
						needs_name = True
				elif not curr_fn or "@" in curr_fn:
					clean_fn = clean_email.split("@")[0].replace(".", " ").replace("_", " ").title()
					needs_name = True

				if needs_enable or needs_phone or needs_mob or needs_name:
					updates = {}
					if needs_enable:
						updates["enabled"] = 1
					if clean_mob:
						if not user_vals.get("phone"):
							updates["phone"] = clean_mob
						if not user_vals.get("mobile_no") and not frappe.db.exists("User", {"mobile_no": clean_mob}):
							updates["mobile_no"] = clean_mob
					if needs_name and clean_fn:
						names = clean_fn.split(" ", 1)
						updates["first_name"] = names[0]
						updates["last_name"] = names[1] if len(names) > 1 else ""
						updates["full_name"] = clean_fn
					if updates:
						frappe.db.set_value("User", clean_email, updates, update_modified=False)
		return clean_email
	except Exception as e:
		frappe.clear_messages()
		frappe.log_error("ConnectFest User Creation Error", str(e))
		return clean_email


CONNECTFEST_SUPER_ADMIN_ROLES = ("Administrator", "System Manager")

CONNECTFEST_MODULE_ROLES = {
	"gallery": "ConnectFest Gallery Admin",
	"stall": "ConnectFest Stall Admin",
	"sponsor": "ConnectFest Sponsor Admin",
	"bni_members": "ConnectFest BNI Member Admin",
	"terms": "ConnectFest Terms Admin",
	"dashboard": "ConnectFest Dashboard Admin",
	"user_directory": "ConnectFest User Directory Admin",
	"referral": "ConnectFest Referral Admin",
	"stall_leads": "ConnectFest Stall Leads Viewer",
}

CONNECTFEST_SCANNER_ROLES = {
	"exhibitor": "ConnectFest Exhibitor Scanner",
	"visitor": "ConnectFest Visitor Scanner",
	"event": "ConnectFest Event Scanner",
}

CONNECTFEST_LEGACY_SCANNER_ROLES = ("ConnectFest Gate Scanner", "Gate Scanner")

CONNECTFEST_ROLE_LABELS = {
	"ConnectFest Admin": "Super Admin",
	"ConnectFest Gallery Admin": "Gallery Admin (CRUD)",
	"ConnectFest Stall Admin": "Stall & Tier Pricing Admin (CRUD)",
	"ConnectFest Sponsor Admin": "Sponsor Admin (CRUD)",
	"ConnectFest BNI Member Admin": "BNI Member Admin (CRUD)",
	"ConnectFest Terms Admin": "Terms & Conditions Admin (CRUD)",
	"ConnectFest Dashboard Admin": "Dashboard Admin",
	"ConnectFest User Directory Admin": "User Directory Admin",
	"ConnectFest Referral Admin": "Referral Code Admin",
	"ConnectFest Stall Leads Viewer": "Stall Leads Viewer (GET)",
	"ConnectFest Exhibitor Scanner": "Exhibitor Pass Scanner",
	"ConnectFest Visitor Scanner": "Visitor Pass Scanner",
	"ConnectFest Event Scanner": "BNI Event Pass Scanner",
	"ConnectFest Gate Scanner": "All Passes Gate Scanner",
}

CONNECTFEST_ALL_MANAGED_ROLES = (
	"ConnectFest Admin",
	"System Manager",
	"ConnectFest Gallery Admin",
	"ConnectFest Stall Admin",
	"ConnectFest Sponsor Admin",
	"ConnectFest BNI Member Admin",
	"ConnectFest Terms Admin",
	"ConnectFest Dashboard Admin",
	"ConnectFest User Directory Admin",
	"ConnectFest Referral Admin",
	"ConnectFest Stall Leads Viewer",
	"ConnectFest Exhibitor Scanner",
	"ConnectFest Visitor Scanner",
	"ConnectFest Event Scanner",
	"ConnectFest Gate Scanner",
)

ROLE_ALIASES = {
	# Gallery CRUD
	"gallery": "ConnectFest Gallery Admin",
	"gallery_admin": "ConnectFest Gallery Admin",
	"gallery_crud": "ConnectFest Gallery Admin",
	"connectfest_gallery_admin": "ConnectFest Gallery Admin",
	# Stall + Tier Pricing CRUD
	"stall": "ConnectFest Stall Admin",
	"stalls": "ConnectFest Stall Admin",
	"stall_admin": "ConnectFest Stall Admin",
	"stall_crud": "ConnectFest Stall Admin",
	"tier_pricing": "ConnectFest Stall Admin",
	"pricing": "ConnectFest Stall Admin",
	"stall_pricing": "ConnectFest Stall Admin",
	"stall_and_pricing": "ConnectFest Stall Admin",
	"connectfest_stall_admin": "ConnectFest Stall Admin",
	# Sponsor CRUD (including common spelling variants)
	"sponsor": "ConnectFest Sponsor Admin",
	"sponsors": "ConnectFest Sponsor Admin",
	"sponser": "ConnectFest Sponsor Admin",
	"sponsers": "ConnectFest Sponsor Admin",
	"sponsor_admin": "ConnectFest Sponsor Admin",
	"sponser_admin": "ConnectFest Sponsor Admin",
	"sponsor_crud": "ConnectFest Sponsor Admin",
	"connectfest_sponsor_admin": "ConnectFest Sponsor Admin",
	# BNI Member CRUD
	"bni": "ConnectFest BNI Member Admin",
	"bni_member": "ConnectFest BNI Member Admin",
	"bni_members": "ConnectFest BNI Member Admin",
	"bni_admin": "ConnectFest BNI Member Admin",
	"bni_member_admin": "ConnectFest BNI Member Admin",
	"bni_member_crud": "ConnectFest BNI Member Admin",
	"connectfest_bni_member_admin": "ConnectFest BNI Member Admin",
	# Terms & Conditions CRUD
	"terms": "ConnectFest Terms Admin",
	"terms_and_conditions": "ConnectFest Terms Admin",
	"terms_conditions": "ConnectFest Terms Admin",
	"tnc": "ConnectFest Terms Admin",
	"terms_admin": "ConnectFest Terms Admin",
	"terms_crud": "ConnectFest Terms Admin",
	"connectfest_terms_admin": "ConnectFest Terms Admin",
	# Dashboard
	"dashboard": "ConnectFest Dashboard Admin",
	"dashboard_admin": "ConnectFest Dashboard Admin",
	"connectfest_dashboard_admin": "ConnectFest Dashboard Admin",
	# User Directory
	"user_directory": "ConnectFest User Directory Admin",
	"user_dir": "ConnectFest User Directory Admin",
	"directory": "ConnectFest User Directory Admin",
	"user_directory_admin": "ConnectFest User Directory Admin",
	"connectfest_user_directory_admin": "ConnectFest User Directory Admin",
	# Referral Code Generation
	"referral": "ConnectFest Referral Admin",
	"referral_code": "ConnectFest Referral Admin",
	"referal": "ConnectFest Referral Admin",
	"referal_code": "ConnectFest Referral Admin",
	"referral_admin": "ConnectFest Referral Admin",
	"referal_admin": "ConnectFest Referral Admin",
	"referral_code_generate": "ConnectFest Referral Admin",
	"referal_code_generate": "ConnectFest Referral Admin",
	"connectfest_referral_admin": "ConnectFest Referral Admin",
	# Stall Leads Viewer (GET-only)
	"stall_leads": "ConnectFest Stall Leads Viewer",
	"stall_lead": "ConnectFest Stall Leads Viewer",
	"leads": "ConnectFest Stall Leads Viewer",
	"lead": "ConnectFest Stall Leads Viewer",
	"visitor_leads": "ConnectFest Stall Leads Viewer",
	"stall_leads_view": "ConnectFest Stall Leads Viewer",
	"leads_view": "ConnectFest Stall Leads Viewer",
	"stall_leads_viewer": "ConnectFest Stall Leads Viewer",
	"connectfest_stall_leads_viewer": "ConnectFest Stall Leads Viewer",
	# Pass Scanners
	"exhibitor": "ConnectFest Exhibitor Scanner",
	"exhibitor_scan": "ConnectFest Exhibitor Scanner",
	"exhibitor_scanner": "ConnectFest Exhibitor Scanner",
	"exhibitor_pass": "ConnectFest Exhibitor Scanner",
	"scan_exhibitor": "ConnectFest Exhibitor Scanner",
	"connectfest_exhibitor_scanner": "ConnectFest Exhibitor Scanner",
	"visitor": "ConnectFest Visitor Scanner",
	"visitor_scan": "ConnectFest Visitor Scanner",
	"visitor_scanner": "ConnectFest Visitor Scanner",
	"visitor_pass": "ConnectFest Visitor Scanner",
	"scan_visitor": "ConnectFest Visitor Scanner",
	"connectfest_visitor_scanner": "ConnectFest Visitor Scanner",
	"event": "ConnectFest Event Scanner",
	"event_scan": "ConnectFest Event Scanner",
	"event_scanner": "ConnectFest Event Scanner",
	"bni_event": "ConnectFest Event Scanner",
	"bni_event_scanner": "ConnectFest Event Scanner",
	"event_attendee": "ConnectFest Event Scanner",
	"event_pass": "ConnectFest Event Scanner",
	"scan_event": "ConnectFest Event Scanner",
	"connectfest_event_scanner": "ConnectFest Event Scanner",
	"gate_scanner": "ConnectFest Gate Scanner",
	"scanner": "ConnectFest Gate Scanner",
	"all_scanner": "ConnectFest Gate Scanner",
	"full_scanner": "ConnectFest Gate Scanner",
	"connectfest_gate_scanner": "ConnectFest Gate Scanner",
	# Super Admin
	"admin": "ConnectFest Admin",
	"super_admin": "ConnectFest Admin",
	"connectfest_admin": "ConnectFest Admin",
	"system_manager": "System Manager",
}

ROLE_TO_ACCESS_KEY = {
	"ConnectFest Admin": "administrator",
	"System Manager": "administrator",
	"Administrator": "administrator",
	"ConnectFest Gallery Admin": "gallery",
	"ConnectFest Stall Admin": "stall",
	"ConnectFest Sponsor Admin": "sponsor",
	"ConnectFest BNI Member Admin": "bni_members",
	"ConnectFest Terms Admin": "terms",
	"ConnectFest Dashboard Admin": "dashboard",
	"ConnectFest User Directory Admin": "user_directory",
	"ConnectFest Referral Admin": "referral",
	"ConnectFest Stall Leads Viewer": "stall_leads",
	"ConnectFest Exhibitor Scanner": "exhibitor_scanner",
	"ConnectFest Visitor Scanner": "visitor_scanner",
	"ConnectFest Event Scanner": "event_scanner",
	"ConnectFest Gate Scanner": "gate_scanner",
}

RESOURCE_MODULE_MAP = {
	# Gallery CRUD
	"gallery management": "gallery",
	# Stall + Tier Pricing CRUD
	"stall management": "stall",
	"stall creation": "stall",
	"stall updates": "stall",
	"stall deletion": "stall",
	"stall crn controls": "stall",
	"stall block/unblock controls": "stall",
	"stall hold configuration": "stall",
	"bulk stall creation": "stall",
	"admin stall inventory": "stall",
	"admin stall details": "stall",
	"admin book stall": "stall",
	"record payment": ("stall", "bni_members"),
	"tier pricing creation": "stall",
	"tier pricing updates": "stall",
	"tier pricing deletion": "stall",
	"pricing updates": "stall",
	"dynamic pricing updates": "stall",
	# Sponsor CRUD
	"sponsor management": "sponsor",
	"sponsor registration management": "sponsor",
	"blocked ip management": "sponsor",
	# BNI Member CRUD ONLY
	"bni member management": "bni_members",
	"bni members view": "bni_members",
	"bni member details": "bni_members",
	"bni member update": "bni_members",
	"bni member deletion": "bni_members",
	# Terms & Conditions CRUD
	"terms and conditions": "terms",
	# Dashboard
	"admin dashboard data": "dashboard",
	# User Directory
	"user directory access": "user_directory",
	"user status controls": "user_directory",
	"user details access": "user_directory",
	"scanner users directory": "user_directory",
	# Export Reports (Super Admin + all Admin Panel Sub-Admin module roles, excluding attendee referral delegation)
	"export bookings report": tuple(k for k in CONNECTFEST_MODULE_ROLES if k not in ("referral", "stall_leads")),
	# Referral Code Generation & View
	"referral code generation": "referral",
	"referral code view": "referral",
	# Stall Leads (GET-only view of all exhibitor captured leads)
	"stall leads view": "stall_leads",
}


def ensure_connectfest_roles(role_names=None):
	"""Ensures all required ConnectFest RBAC roles exist in Frappe's Role doctype."""
	targets = role_names or CONNECTFEST_ALL_MANAGED_ROLES
	for r_name in targets:
		if not r_name or frappe.db.exists("Role", r_name):
			continue
		doc = frappe.get_doc({
			"doctype": "Role",
			"role_name": r_name,
			"desk_access": 1 if r_name in ("System Manager", "ConnectFest Admin") else 0,
		})
		doc.insert(ignore_permissions=True)


def _resolve_user_doc_name(user=None):
	"""Resolves an email or username alias to its canonical Frappe User document name."""
	u = user or (getattr(frappe.session, "user", None) if hasattr(frappe, "session") else None)
	if not u or u == "Guest":
		return None
	raw = str(u).strip()
	clean = raw.lower()
	if clean in ("administrator", "admin"):
		return "Administrator"
	if "@" in clean:
		admin_email = frappe.db.get_value("User", "Administrator", "email")
		if admin_email and admin_email.strip().lower() == clean:
			return "Administrator"
		by_name = frappe.db.get_value("User", {"name": raw}, "name") or frappe.db.get_value("User", {"name": clean}, "name")
		if by_name:
			return by_name
		by_email = frappe.db.get_value("User", {"email": clean}, "name")
		if by_email:
			return by_email
	if frappe.db.exists("User", raw):
		return raw
	if frappe.db.exists("User", clean):
		return clean
	return raw


def _get_clean_user_roles(user=None):
	"""Returns all active Frappe roles for user excluding Frappe's built-in All/Guest."""
	u = _resolve_user_doc_name(user)
	if not u or not frappe.db.exists("User", u):
		return []
	return [r for r in frappe.get_roles(u) if r not in ("All", "Guest")]


def _sync_user_scanner_cache(user_name, roles):
	"""Keeps legacy Redis gate-scanner set in sync so scoped scanners are not over-privileged."""
	if not user_name:
		return
	try:
		cache = frappe.cache()
		if any(r in CONNECTFEST_LEGACY_SCANNER_ROLES for r in (roles or [])):
			cache.sadd("connectfest:scanner_users", user_name)
		else:
			cache.srem("connectfest:scanner_users", user_name)
	except Exception:
		pass


def _truthy_flag(val):
	"""Converts flexible boolean/string flag values into True/False."""
	if isinstance(val, bool):
		return val
	if isinstance(val, (int, float)):
		return val != 0
	s = str(val or "").strip().lower()
	return s in ("1", "true", "yes", "on", "enable", "enabled", "allow")


def normalize_connectfest_roles(raw_roles=None, data=None, **kwargs):
	"""
	Parses role lists, comma/JSON strings, permission dicts, and boolean flags
	into canonical Frappe Role names. Returns (canonical_roles, unknown_tokens).
	"""
	combined = {}
	if isinstance(data, dict):
		combined.update(data)
	combined.update(kwargs)

	tokens = []

	def _collect(item):
		if item is None:
			return
		if isinstance(item, (list, tuple, set)):
			for sub in item:
				_collect(sub)
			return
		if isinstance(item, dict):
			for k, v in item.items():
				if isinstance(v, (bool, int, float)):
					if _truthy_flag(v):
						tokens.append(str(k))
				elif isinstance(v, str) and v.strip().lower() in ("1", "true", "yes", "on", "enable", "enabled", "allow"):
					tokens.append(str(k))
				elif isinstance(v, str) and v.strip().lower() in ("0", "false", "no", "off", "disable", "disabled", "deny", ""):
					continue
				else:
					tokens.append(str(v))
			return
		s = str(item).strip()
		if not s:
			return
		if (s.startswith("[") and s.endswith("]")) or (s.startswith("{") and s.endswith("}")):
			try:
				import json
				_collect(json.loads(s))
				return
			except Exception:
				pass
		for part in s.split(","):
			part = part.strip()
			if part:
				tokens.append(part)

	for source in (
		raw_roles,
		combined.get("roles"),
		combined.get("role"),
		combined.get("access"),
		combined.get("permissions"),
		combined.get("modules"),
	):
		_collect(source)

	scan_type_val = combined.get("scan_type") or combined.get("scanner_type") or combined.get("scanner_scope")
	if scan_type_val:
		if isinstance(scan_type_val, str) and scan_type_val.strip().lower() in ("all", "both"):
			tokens.extend(["exhibitor_scanner", "visitor_scanner", "event_scanner"])
		else:
			_collect(scan_type_val)

	flag_map = {
		"gallery": "ConnectFest Gallery Admin",
		"gallery_access": "ConnectFest Gallery Admin",
		"stall": "ConnectFest Stall Admin",
		"stall_access": "ConnectFest Stall Admin",
		"tier_pricing": "ConnectFest Stall Admin",
		"tier_pricing_access": "ConnectFest Stall Admin",
		"pricing": "ConnectFest Stall Admin",
		"sponsor": "ConnectFest Sponsor Admin",
		"sponser": "ConnectFest Sponsor Admin",
		"sponsor_access": "ConnectFest Sponsor Admin",
		"sponser_access": "ConnectFest Sponsor Admin",
		"bni": "ConnectFest BNI Member Admin",
		"bni_members": "ConnectFest BNI Member Admin",
		"bni_members": "ConnectFest BNI Member Admin",
		"bni_access": "ConnectFest BNI Member Admin",
		"bni_member_access": "ConnectFest BNI Member Admin",
		"terms": "ConnectFest Terms Admin",
		"terms_and_conditions": "ConnectFest Terms Admin",
		"terms_access": "ConnectFest Terms Admin",
		"dashboard": "ConnectFest Dashboard Admin",
		"dashboard_access": "ConnectFest Dashboard Admin",
		"user_directory": "ConnectFest User Directory Admin",
		"user_dir": "ConnectFest User Directory Admin",
		"directory": "ConnectFest User Directory Admin",
		"user_directory_access": "ConnectFest User Directory Admin",
		"referral": "ConnectFest Referral Admin",
		"referral_code": "ConnectFest Referral Admin",
		"referal": "ConnectFest Referral Admin",
		"referal_code": "ConnectFest Referral Admin",
		"referral_access": "ConnectFest Referral Admin",
		"referal_access": "ConnectFest Referral Admin",
		"referral_code_generate": "ConnectFest Referral Admin",
		"referal_code_generate": "ConnectFest Referral Admin",
		"stall_leads": "ConnectFest Stall Leads Viewer",
		"stall_lead": "ConnectFest Stall Leads Viewer",
		"leads": "ConnectFest Stall Leads Viewer",
		"leads_access": "ConnectFest Stall Leads Viewer",
		"stall_leads_access": "ConnectFest Stall Leads Viewer",
		"exhibitor_scanner": "ConnectFest Exhibitor Scanner",
		"scan_exhibitor": "ConnectFest Exhibitor Scanner",
		"exhibitor_scan": "ConnectFest Exhibitor Scanner",
		"visitor_scanner": "ConnectFest Visitor Scanner",
		"scan_visitor": "ConnectFest Visitor Scanner",
		"visitor_scan": "ConnectFest Visitor Scanner",
		"event_scanner": "ConnectFest Event Scanner",
		"scan_event": "ConnectFest Event Scanner",
		"event_scan": "ConnectFest Event Scanner",
		"bni_event_scanner": "ConnectFest Event Scanner",
		"gate_scanner": "ConnectFest Gate Scanner",
		"all_scanner": "ConnectFest Gate Scanner",
	}
	resolved = []
	unknown = []

	for fk, role_name in flag_map.items():
		if fk in combined and _truthy_flag(combined.get(fk)):
			if role_name not in resolved:
				resolved.append(role_name)

	for tok in tokens:
		norm = str(tok).strip().lower().replace("-", "_").replace("&", "_and_").replace(" ", "_")
		while "__" in norm:
			norm = norm.replace("__", "_")
		mapped = ROLE_ALIASES.get(norm)
		if not mapped and tok in CONNECTFEST_ALL_MANAGED_ROLES:
			mapped = tok
		if mapped:
			if mapped not in resolved:
				resolved.append(mapped)
		elif norm not in ("website_user", "user"):
			unknown.append(str(tok).strip())

	return resolved, unknown


def get_user_scanner_scopes(user=None):
	"""Returns set of allowed gate pass scopes ({'exhibitor', 'visitor', 'event'}) for user."""
	u = _resolve_user_doc_name(user)
	if not u:
		return set()
	if is_admin_user(u):
		return set(CONNECTFEST_SCANNER_ROLES.keys())

	roles = set(_get_clean_user_roles(u))
	if any(r in roles for r in CONNECTFEST_LEGACY_SCANNER_ROLES):
		return set(CONNECTFEST_SCANNER_ROLES.keys())

	scopes = {scope for scope, role_name in CONNECTFEST_SCANNER_ROLES.items() if role_name in roles}
	if scopes:
		return scopes

	if not any(r in roles for r in CONNECTFEST_MODULE_ROLES.values()):
		try:
			cache = frappe.cache()
			raw_u = str(user or u).strip()
			if cache.sismember("connectfest:scanner_users", u) or cache.sismember("connectfest:scanner_users", raw_u):
				return set(CONNECTFEST_SCANNER_ROLES.keys())
		except Exception:
			pass
	return set()


def has_scanner_scope(user=None, scope=None):
	"""Checks whether user can scan gate passes (overall or for a specific pass scope)."""
	scopes = get_user_scanner_scopes(user)
	if not scope:
		return bool(scopes)
	return str(scope).strip().lower() in scopes


def has_module_access(user=None, module=None):
	"""Checks whether user is Super Admin or holds the specific module CRUD admin role."""
	u = _resolve_user_doc_name(user)
	if not u:
		return False
	if is_admin_user(u):
		return True
	role_name = CONNECTFEST_MODULE_ROLES.get(str(module or "").strip().lower())
	if not role_name:
		return False
	return role_name in _get_clean_user_roles(u)


def is_staff_user(user=None):
	"""Returns True if user is Super Admin, Module Admin, or Pass Scanner."""
	u = _resolve_user_doc_name(user)
	if not u:
		return False
	if is_admin_user(u) or has_scanner_scope(u):
		return True
	roles = set(_get_clean_user_roles(u))
	return any(r in roles for r in CONNECTFEST_MODULE_ROLES.values())


def _summarize_roles_fast(raw_roles, super_admin_override=None):
	"""Builds canonical RBAC summary in memory from an already-fetched role list (zero DB queries)."""
	clean_roles = [r for r in (raw_roles or []) if r not in ("All", "Guest")]
	role_set = set(clean_roles)
	if super_admin_override is not None:
		super_admin = bool(super_admin_override)
	else:
		super_admin = any(r in CONNECTFEST_SUPER_ADMIN_ROLES for r in role_set)

	if super_admin:
		scanner_scopes = set(CONNECTFEST_SCANNER_ROLES.keys())
	elif any(r in role_set for r in CONNECTFEST_LEGACY_SCANNER_ROLES):
		scanner_scopes = set(CONNECTFEST_SCANNER_ROLES.keys())
	else:
		scanner_scopes = {scope for scope, role_name in CONNECTFEST_SCANNER_ROLES.items() if role_name in role_set}

	modules_allowed = []
	for mod_key, role_name in CONNECTFEST_MODULE_ROLES.items():
		if super_admin or role_name in role_set:
			modules_allowed.append(mod_key)
			if mod_key == "stall":
				modules_allowed.append("tier_pricing")

	access_keys = []
	if super_admin:
		access_keys.append("administrator")
	for r in clean_roles:
		k = ROLE_TO_ACCESS_KEY.get(r)
		if k and k not in access_keys:
			access_keys.append(k)
	if "stall" in access_keys and "tier_pricing" not in access_keys:
		access_keys.append("tier_pricing")

	role_labels = [CONNECTFEST_ROLE_LABELS.get(r, r) for r in clean_roles]
	is_sub_admin = (not super_admin) and any(r in role_set for k, r in CONNECTFEST_MODULE_ROLES.items() if k != "referral")

	permissions = {
		"gallery": "gallery" in modules_allowed,
		"stall": "stall" in modules_allowed,
		"tier_pricing": "tier_pricing" in modules_allowed,
		"sponsor": "sponsor" in modules_allowed,
		"bni_members": "bni_members" in modules_allowed,
		"terms": "terms" in modules_allowed,
		"dashboard": "dashboard" in modules_allowed,
		"user_directory": "user_directory" in modules_allowed,
		"referral": "referral" in modules_allowed,
		"stall_leads": "stall_leads" in modules_allowed,
		"exhibitor_scanner": "exhibitor" in scanner_scopes,
		"visitor_scanner": "visitor" in scanner_scopes,
		"event_scanner": "event" in scanner_scopes,
	}

	return {
		"roles": clean_roles,
		"role_labels": role_labels,
		"access": access_keys,
		"allowed_modules": modules_allowed,
		"scanner_access": {
			"exhibitor": "exhibitor" in scanner_scopes,
			"visitor": "visitor" in scanner_scopes,
			"event": "event" in scanner_scopes,
		},
		"permissions": permissions,
		"is_super_admin": super_admin,
		"is_sub_admin": is_sub_admin,
		"has_admin_access": super_admin or is_sub_admin,
		"is_scanner": bool(scanner_scopes),
	}


def get_user_permissions_summary(user=None):
	"""Builds canonical RBAC summary (roles, access keys, allowed_modules, scanner_access) for API responses."""
	u = _resolve_user_doc_name(user)
	raw_roles = _get_clean_user_roles(u) if u else []
	super_admin = is_admin_user(u) if u else False
	summary = _summarize_roles_fast(raw_roles, super_admin_override=super_admin)
	if u and not summary["is_scanner"]:
		scanner_scopes = get_user_scanner_scopes(u)
		if scanner_scopes:
			summary["is_scanner"] = True
			summary["scanner_access"] = {
				"exhibitor": "exhibitor" in scanner_scopes,
				"visitor": "visitor" in scanner_scopes,
				"event": "event" in scanner_scopes,
			}
			for sc in ("exhibitor", "visitor", "event"):
				summary["permissions"][f"{sc}_scanner"] = sc in scanner_scopes
	return summary


def is_admin_user(user=None):
	"""Checks if a user has Administrator or System Manager privileges."""
	u = user or getattr(frappe.session, "user", None)
	if not u or u == "Guest":
		return False
	clean_u = str(u).strip().lower()
	if clean_u in ["administrator", "admin@example.com"]:
		return True
	if "@" in clean_u:
		admin_email = frappe.db.get_value("User", "Administrator", "email")
		if admin_email and admin_email.strip().lower() == clean_u:
			return True
		user_names = frappe.db.get_values("User", {"email": clean_u}, "name", pluck=True) or [u]
		for un in user_names:
			roles = frappe.get_roles(un)
			if "System Manager" in roles or "Administrator" in roles:
				return True
		return False
	roles = frappe.get_roles(u)
	return "System Manager" in roles or "Administrator" in roles


def is_scanner_user(user=None):
	"""Checks if a user has any Gate Scanner or Administrator privileges."""
	return has_scanner_scope(user)


def check_scanner_status(email=None, **kwargs):
	"""
	Public API to check if an email or mobile has Gate Scanner or Administrator privileges.
	Accessible by guest / unauthenticated users.
	Accepts email, email_id, user_email, mobile_no, phone.
	Returns scanner access status and allowed pass scopes.
	"""
	data = extract_request_data(kwargs)
	target_email = str(email or data.get("email") or data.get("email_id") or data.get("user_email") or "").strip().lower()

	if not target_email:
		mob = str(data.get("mobile_no") or data.get("phone") or kwargs.get("mobile_no") or kwargs.get("phone") or "").strip()
		if mob:
			target_email = (
				frappe.db.get_value("ConnectFest Registration", {"mobile_no": mob}, "email")
				or frappe.db.get_value("ConnectFest Visitor Registration", {"mobile_no": mob}, "email")
				or frappe.db.get_value("ConnectFest BNI Event Registration", {"mobile_no": mob}, "email")
				or frappe.db.get_value("User", {"mobile_no": mob}, "name")
				or frappe.db.get_value("User", {"phone": mob}, "name")
				or ""
			)
			if target_email:
				target_email = target_email.strip().lower()

	if not target_email:
		u_val = str(email or data.get("user") or data.get("username") or "").strip()
		if u_val and (frappe.db.exists("User", u_val) or u_val.lower() in ("administrator", "admin")):
			target_email = u_val

	if not target_email or ("@" not in target_email and not frappe.db.exists("User", target_email)):
		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": "A valid email address or user account is required to check scanner access.",
		}

	scopes = get_user_scanner_scopes(target_email)
	perm_summary = get_user_permissions_summary(target_email)

	return {
		"status": "success",
		"email": target_email,
		"is_scanner": bool(scopes),
		"scanner_access": perm_summary["scanner_access"],
		"roles": perm_summary["roles"],
		"permissions": perm_summary["permissions"],
	}


def get_token_expiry_days():
	"""
	Reads dynamic token expiry days from ConnectFest Settings.
	Falls back to 30 days if not configured or invalid.
	"""
	try:
		val = cint(frappe.db.get_single_value("ConnectFest Settings", "token_expiry_days"))
		return val if val > 0 else 30
	except Exception:
		return 30


def _read_expiry_seconds_for_prefix(prefix=""):
	"""Reads unit + value for a prefix ('', 'admin_', or 'staff_') from ConnectFest Settings."""
	try:
		unit = (frappe.db.get_single_value("ConnectFest Settings", f"{prefix}token_expiry_unit") or "Days").strip().lower()
		if unit == "seconds":
			secs = cint(frappe.db.get_single_value("ConnectFest Settings", f"{prefix}token_expiry_seconds"))
			if secs > 0:
				return secs
		elif unit == "minutes":
			mins = cint(frappe.db.get_single_value("ConnectFest Settings", f"{prefix}token_expiry_minutes"))
			if mins > 0:
				return mins * 60
		else:
			days = cint(frappe.db.get_single_value("ConnectFest Settings", f"{prefix}token_expiry_days"))
			if days > 0:
				return days * 86400
	except Exception:
		pass
	return None


def get_token_expiry_seconds(token_scope="user"):
	"""
	Reads dynamic token expiry from ConnectFest Settings for 'admin', 'staff', or 'user'.
	Falls back to user token expiry (or 30 days) if scope-specific value is unset.
	"""
	scope = str(token_scope or "user").strip().lower()
	if scope == "admin":
		val = _read_expiry_seconds_for_prefix("admin_")
		if val:
			return val
	elif scope == "staff":
		val = _read_expiry_seconds_for_prefix("staff_")
		if val:
			return val

	user_val = _read_expiry_seconds_for_prefix("")
	if user_val:
		return user_val
	return int(get_token_expiry_days() * 86400)


def _get_request_fingerprint():
	"""Extracts (client_ip, user_agent) from the current HTTP request if available."""
	if not (hasattr(frappe, "request") and frappe.request):
		return "", ""
	ip = ""
	ua = ""
	try:
		x_fwd = frappe.request.headers.get("X-Forwarded-For") if hasattr(frappe.request, "headers") else None
		if x_fwd:
			ip = str(x_fwd).split(",")[0].strip()
		elif getattr(frappe.request, "remote_addr", None):
			ip = str(frappe.request.remote_addr).strip()
	except Exception:
		pass
	try:
		raw_ua = frappe.request.headers.get("User-Agent") if hasattr(frappe.request, "headers") else None
		if raw_ua:
			ua = str(raw_ua).strip()[:500]
	except Exception:
		pass
	return ip, ua


def generate_auth_token(user, role_type=None, expiry_days=None):
	"""
	Generates a cryptographically secure, high-entropy, subdomain-safe auth token.
	Format: cftk_<random_hex_24> (53 chars, URL-safe, unguessable).
	Reads dynamic expiry (seconds/minutes/days) from ConnectFest Settings if not explicitly passed.
	Stores token in:
	1. Redis: connectfest:token:{token} -> {"user": user, "role_type": role_type, "created_at": ...}
	2. Redis Frappe session cache: frappe.cache().hset("session", token, ...)
	3. MariaDB tabSessions: INSERT INTO tabSessions (sid, user, status, lastupdate, sessiondata)
	4. If admin: connectfest:admin_session_sid:{token}
	5. Tracks token in connectfest:user_tokens:{user} for comprehensive logout revocation.
	Returns token string.
	"""
	clean_user = (user or "").strip()
	if not clean_user or clean_user == "Guest":
		return None
	token = f"cftk_{secrets.token_hex(24)}"
	if expiry_days is None or expiry_days <= 0:
		if role_type == "admin" or is_admin_user(clean_user):
			token_scope = "admin"
		elif is_staff_user(clean_user):
			token_scope = "staff"
		else:
			token_scope = "user"
		expiry_secs = get_token_expiry_seconds(token_scope)
	else:
		expiry_secs = int(expiry_days * 86400)
	now_dt = frappe.utils.now()

	# 1. Redis token mapping
	req_ip, req_ua = _get_request_fingerprint()
	cache = frappe.cache()
	token_data = {
		"user": clean_user,
		"role_type": role_type or ("Administrator" if is_admin_user(clean_user) else "Attendee"),
		"created_at": str(now_dt),
		"ip_address": req_ip,
		"user_agent": req_ua,
	}
	try:
		cache.setex(f"{TOKEN_CACHE_PREFIX}{token}", expiry_secs, json.dumps(token_data))
		cache.sadd(f"connectfest:user_tokens:{clean_user}", token)
		cache.expire(f"connectfest:user_tokens:{clean_user}", expiry_secs)
	except Exception:
		pass

	# 2. Redis Frappe session cache
	try:
		cache.hset("session", token, {
			"user": clean_user,
			"session_country": "",
			"last_updated": str(now_dt),
			"data": {"user": clean_user}
		})
	except Exception:
		pass

	# 3. MariaDB tabSessions (so all native Frappe SQL queries find the token as an Active session)
	try:
		frappe.db.sql("""
			INSERT INTO `tabSessions` (sessiondata, user, lastupdate, sid, status)
			VALUES (%s, %s, %s, %s, 'Active')
			ON DUPLICATE KEY UPDATE status = 'Active', lastupdate = %s
		""", (json.dumps({"user": clean_user}), clean_user, now_dt, token, now_dt))
		frappe.db.commit()
	except Exception:
		pass

	# 4. Redis admin session cache if admin
	if role_type == "admin" or is_admin_user(clean_user):
		try:
			cache.setex(f"connectfest:admin_session_sid:{token}", expiry_secs, clean_user)
			cache.setex("connectfest:active_admin_session", min(28800, expiry_secs), clean_user)
		except Exception:
			pass

	# 5. Store in Frappe DocType 'ConnectFest Auth Token' for Frappe Desk visibility and management
	try:
		user_fn = (
			frappe.db.get_value("ConnectFest Registration", {"email": clean_user}, "full_name")
			or frappe.db.get_value("ConnectFest Visitor Registration", {"email": clean_user}, "full_name")
			or frappe.db.get_value("ConnectFest BNI Event Registration", {"email": clean_user}, "full_name")
			or frappe.db.get_value("User", clean_user, "full_name")
			or clean_user.split("@")[0].title()
		)
		exp_dt = frappe.utils.add_to_date(now_dt, seconds=expiry_secs)
		token_doc_payload = {
			"doctype": "ConnectFest Auth Token",
			"token": token,
			"user": clean_user,
			"registered_user": user_fn,
			"role_type": role_type or ("Administrator" if is_admin_user(clean_user) else "Attendee"),
			"status": "Active",
			"expires_at": exp_dt,
			"last_active_at": now_dt,
		}
		if frappe.db.has_column("ConnectFest Auth Token", "ip_address"):
			token_doc_payload["ip_address"] = req_ip
		if frappe.db.has_column("ConnectFest Auth Token", "user_agent"):
			token_doc_payload["user_agent"] = req_ua
		token_doc = frappe.get_doc(token_doc_payload)
		token_doc.flags.ignore_permissions = True
		token_doc.insert()
		frappe.db.commit()
	except Exception as e:
		frappe.log_error("ConnectFest Auth Token Save Error", str(e))

	return token


def extract_token_from_request(data=None, **kwargs):
	"""
	Extracts authentication token or session ID from all standard locations:
	1. HTTP Header: X-Auth-Token (Primary)
	2. HTTP Header: Authorization (Bearer <token>)
	3. HTTP Header: X-Frappe-Session-Id, token, sid
	4. Kwargs / Form Dict / Query Params: x_auth_token, x-auth-token, token
	5. JSON Body: x_auth_token, x-auth-token, token
	6. Cookie: sid, token (backward compatibility)
	"""
	token = None

	# Check headers (X-Auth-Token prioritized)
	if hasattr(frappe, "request") and frappe.request:
		token = (
			frappe.get_request_header("X-Auth-Token")
			or frappe.get_request_header("x-auth-token")
			or frappe.get_request_header("X-Admin-Token")
		)
		if not token:
			auth_hdr = frappe.get_request_header("Authorization", "")
			if auth_hdr:
				parts = auth_hdr.strip().split(" ", 1)
				if len(parts) == 2 and parts[0].lower() == "bearer":
					token = parts[1].strip()
				elif len(parts) == 1 and not parts[0].lower().startswith("basic"):
					token = parts[0].strip()

		if not token:
			token = (
				frappe.get_request_header("token")
				or frappe.get_request_header("X-Frappe-Session-Id")
				or frappe.get_request_header("sid")
			)

	# Check kwargs
	if not token and kwargs:
		token = (
			kwargs.get("x_auth_token")
			or kwargs.get("x-auth-token")
			or kwargs.get("token")
			or kwargs.get("auth_token")
			or kwargs.get("access_token")
			or kwargs.get("sid")
			or kwargs.get("admin_token")
		)

	# Check form_dict
	if not token and hasattr(frappe, "local") and hasattr(frappe.local, "form_dict") and frappe.local.form_dict:
		token = (
			frappe.local.form_dict.get("x_auth_token")
			or frappe.local.form_dict.get("x-auth-token")
			or frappe.local.form_dict.get("token")
			or frappe.local.form_dict.get("auth_token")
			or frappe.local.form_dict.get("access_token")
			or frappe.local.form_dict.get("sid")
			or frappe.local.form_dict.get("admin_token")
		)

	# Check data dict or parse request JSON body
	req_data = data
	if not token and req_data is None:
		try:
			req_data = extract_request_data(kwargs)
		except Exception:
			req_data = None

	if not token and req_data and isinstance(req_data, dict):
		token = (
			req_data.get("x_auth_token")
			or req_data.get("x-auth-token")
			or req_data.get("token")
			or req_data.get("auth_token")
			or req_data.get("access_token")
			or req_data.get("sid")
			or req_data.get("admin_token")
		)

	# Check cookies (explicit ConnectFest token cookie only; never auto-login via Frappe Desk 'sid' cookie)
	if not token and hasattr(frappe, "request") and frappe.request and hasattr(frappe.request, "cookies"):
		token = frappe.request.cookies.get("token")

	if token:
		token = str(token).strip()
		if token in ("Guest", "None", "null", "undefined", ""):
			return None
		return token
	return None


def resolve_token_or_session(token_or_sid):
	"""
	Resolves a token or sid to an authenticated user string.
	Checks:
	1. Blacklist check: connectfest:revoked_token:{token}
	2. MariaDB Expired check: sid = %s AND status = 'Expired'
	3. Redis connectfest:token:{token}
	4. Redis connectfest:admin_session_sid:{token}
	5. Redis session hash: session:{token}
	6. MariaDB tabSessions: sid = %s AND status = 'Active'
	Verifies user is enabled.
	Returns user email / ID or None.
	"""
	if not token_or_sid or token_or_sid in ("Guest", "None", "null", "undefined", ""):
		return None

	clean_tok = str(token_or_sid).strip()
	cache = frappe.cache()

	# 1. Immediate rejection if token was revoked
	try:
		if cache.get(f"connectfest:revoked_token:{clean_tok}"):
			return None
	except Exception:
		pass

	# 2. Immediate rejection if marked Expired in MariaDB tabSessions or Logged Out in ConnectFest Auth Token
	if hasattr(frappe, "db") and frappe.db:
		try:
			is_expired = frappe.db.sql(
				"SELECT 1 FROM `tabSessions` WHERE sid = %s AND status = 'Expired' LIMIT 1",
				(clean_tok,),
			)
			if is_expired:
				return None

			if frappe.db.table_exists("ConnectFest Auth Token"):
				cftk_status = frappe.db.get_value("ConnectFest Auth Token", {"token": clean_tok}, ["status", "expires_at"], as_dict=True)
				if cftk_status:
					if cftk_status.status in ("Logged Out", "Expired"):
						return None
					if cftk_status.expires_at and cftk_status.expires_at < frappe.utils.now_datetime():
						frappe.db.set_value("ConnectFest Auth Token", {"token": clean_tok}, "status", "Expired")
						return None
		except Exception:
			pass

	resolved_user = None
	stored_ip = ""
	stored_ua = ""

	# 3. Redis connectfest:token:{token}
	try:
		tok_val = cache.get(f"{TOKEN_CACHE_PREFIX}{clean_tok}")
		if tok_val:
			if isinstance(tok_val, bytes):
				tok_val = tok_val.decode("utf-8")
			if isinstance(tok_val, str) and tok_val.startswith("{"):
				tok_dict = json.loads(tok_val)
				resolved_user = tok_dict.get("user")
				stored_ip = (tok_dict.get("ip_address") or "").strip()
				stored_ua = (tok_dict.get("user_agent") or "").strip()
			elif isinstance(tok_val, str):
				resolved_user = tok_val
	except Exception:
		pass

	# 4. Redis connectfest:admin_session_sid:{token}
	if not resolved_user:
		try:
			admin_u = cache.get(f"connectfest:admin_session_sid:{clean_tok}")
			if admin_u:
				if isinstance(admin_u, bytes):
					admin_u = admin_u.decode("utf-8")
				resolved_user = str(admin_u).strip()
		except Exception:
			pass

	# 5. Redis session hash
	if not resolved_user:
		try:
			sess_obj = cache.hget("session", clean_tok)
			if sess_obj and isinstance(sess_obj, dict):
				resolved_user = sess_obj.get("user")
		except Exception:
			pass

	# 6. MariaDB tabSessions
	if not resolved_user and hasattr(frappe, "db") and frappe.db:
		try:
			res = frappe.db.sql(
				"SELECT user FROM `tabSessions` WHERE sid = %s AND status = 'Active' LIMIT 1",
				(clean_tok,),
			)
			if res and res[0][0]:
				resolved_user = res[0][0]
		except Exception:
			pass

	if resolved_user and resolved_user != "Guest":
		resolved_user = str(resolved_user).strip()

		# Anti-Hijack Fingerprint Check (Admin & Staff only; not enforced on normal attendees):
		# Both IP Address and User-Agent must match strictly
		if hasattr(frappe, "request") and frappe.request and is_staff_user(resolved_user):
			if not stored_ua and not stored_ip and hasattr(frappe, "db") and frappe.db:
				try:
					if frappe.db.table_exists("ConnectFest Auth Token") and frappe.db.has_column("ConnectFest Auth Token", "user_agent"):
						fp_row = frappe.db.get_value(
							"ConnectFest Auth Token",
							{"token": clean_tok},
							["ip_address", "user_agent"],
							as_dict=True,
						)
						if fp_row:
							stored_ip = (fp_row.get("ip_address") or "").strip()
							stored_ua = (fp_row.get("user_agent") or "").strip()
				except Exception:
					pass

			cur_ip, cur_ua = _get_request_fingerprint()
			ip_mismatch = bool(stored_ip and cur_ip != stored_ip)
			if ip_mismatch:
				try:
					if hasattr(frappe, "db") and frappe.db and frappe.db.table_exists("ConnectFest Auth Token"):
						upd = {}
						if frappe.db.has_column("ConnectFest Auth Token", "hijack_ip"):
							upd["hijack_ip"] = cur_ip
						if frappe.db.has_column("ConnectFest Auth Token", "hijack_user_agent"):
							upd["hijack_user_agent"] = cur_ua
						if frappe.db.has_column("ConnectFest Auth Token", "hijack_detected_at"):
							upd["hijack_detected_at"] = frappe.utils.now()
						if upd:
							frappe.db.set_value("ConnectFest Auth Token", {"token": clean_tok}, upd)
				except Exception:
					pass
				revoke_auth_token(token_or_sid=clean_tok)
				return None
		# Verify user exists and is not disabled
		if hasattr(frappe, "db") and frappe.db and frappe.db.exists("User", resolved_user):
			enabled = cint(frappe.db.get_value("User", resolved_user, "enabled"))
			if not enabled:
				return None
		return resolved_user

	return None


def authenticate_token_request(token_or_sid=None, data=None, **kwargs):
	"""
	Extracts and resolves token, and sets frappe.session.user and frappe.local.session.
	Preserves frappe.local.form_dict across frappe.set_user().
	Returns resolved user or None.
	"""
	tok = token_or_sid or extract_token_from_request(data=data, **kwargs)
	if not tok:
		return None

	resolved_user = resolve_token_or_session(tok)
	if resolved_user and resolved_user != "Guest":
		orig_fd = getattr(frappe.local, "form_dict", None)
		try:
			frappe.set_user(resolved_user)
			if hasattr(frappe, "session"):
				frappe.session.user = resolved_user
				frappe.session.sid = tok
			if hasattr(frappe, "local") and hasattr(frappe.local, "session"):
				frappe.local.session.user = resolved_user
				frappe.local.session.sid = tok
		finally:
			if orig_fd is not None:
				frappe.local.form_dict = orig_fd
		return resolved_user
	return None


def validate_custom_auth_token():
	"""
	Frappe auth_hooks callback. Runs inside frappe.app.validate_auth().
	Authenticates requests carrying Bearer token or X-Auth-Token headers.
	Preserves frappe.local.form_dict across all session transitions so desk RPC calls
	never lose their arguments.
	"""
	if not hasattr(frappe, "request") or not frappe.request:
		return

	# Only authenticate if explicit API token headers are present
	tok = (
		frappe.get_request_header("X-Auth-Token")
		or frappe.get_request_header("x-auth-token")
		or frappe.get_request_header("X-Admin-Token")
	)
	if not tok:
		auth_hdr = frappe.get_request_header("Authorization", "")
		if auth_hdr and auth_hdr.lower().startswith("bearer "):
			tok = auth_hdr.split(" ", 1)[1].strip()

	if not tok:
		# No custom API token passed. Let Frappe handle native cookie/session authentication
		return

	orig_fd = getattr(frappe.local, "form_dict", None)
	try:
		resolved = resolve_token_or_session(tok)
		if resolved and resolved != "Guest":
			frappe.set_user(resolved)
			if hasattr(frappe, "session"):
				frappe.session.user = resolved
				frappe.session.sid = tok
			if hasattr(frappe, "local") and hasattr(frappe.local, "session"):
				frappe.local.session.user = resolved
				frappe.local.session.sid = tok
		else:
			# Explicit invalid or expired token passed on an API request!
			frappe.set_user("Guest")
			if hasattr(frappe, "session"):
				frappe.session.user = "Guest"
			if hasattr(frappe, "local") and hasattr(frappe.local, "session"):
				frappe.local.session.user = "Guest"
	finally:
		if orig_fd is not None:
			frappe.local.form_dict = orig_fd


def revoke_auth_token(token_or_sid=None, user=None):
	"""
	Revokes an active token and clears it from Redis and MariaDB.
	Also adds the token to a revoked blacklist to guarantee rejection.
	"""
	cache = frappe.cache()
	revoked_tokens = set()

	if token_or_sid and token_or_sid != "Guest":
		clean_tok = str(token_or_sid).strip()
		revoked_tokens.add(clean_tok)

	if user and user != "Guest":
		clean_u = str(user).strip()
		# Retrieve all tokens associated with this user
		try:
			user_toks = cache.smembers(f"connectfest:user_tokens:{clean_u}")
			if user_toks:
				for ut in user_toks:
					if isinstance(ut, bytes):
						ut = ut.decode("utf-8")
					if ut:
						revoked_tokens.add(str(ut).strip())
			cache.delete(f"connectfest:user_tokens:{clean_u}")
		except Exception:
			pass

		# Expire all sessions in MariaDB for this user
		try:
			frappe.db.sql("UPDATE `tabSessions` SET status = 'Expired' WHERE user = %s", (clean_u,))
			if frappe.db.table_exists("ConnectFest Auth Token"):
				frappe.db.sql("""
					UPDATE `tabConnectFest Auth Token`
					SET status = 'Logged Out', logged_out_at = NOW()
					WHERE user = %s AND status = 'Active'
				""", (clean_u,))
			frappe.db.commit()
		except Exception:
			pass

	# Revoke and blacklist each token
	for tok in revoked_tokens:
		if not tok or tok == "Guest":
			continue
		try:
			cache.delete(f"{TOKEN_CACHE_PREFIX}{tok}")
			cache.delete(f"connectfest:admin_session_sid:{tok}")
			cache.hdel("session", tok)
			# Blacklist token for 30 days so resolve_token_or_session immediately rejects it
			cache.setex(f"connectfest:revoked_token:{tok}", 30 * 86400, "1")
		except Exception:
			pass
		try:
			frappe.db.sql("UPDATE `tabSessions` SET status = 'Expired' WHERE sid = %s", (tok,))
			if frappe.db.table_exists("ConnectFest Auth Token"):
				frappe.db.sql("""
					UPDATE `tabConnectFest Auth Token`
					SET status = 'Logged Out', logged_out_at = NOW()
					WHERE token = %s
				""", (tok,))
			frappe.db.commit()
		except Exception:
			pass

	# Clear active admin session key if user was admin
	if user and (is_admin_user(user) or str(user).lower() in ("administrator", "admin@example.com")):
		try:
			cache.delete("connectfest:active_admin_session")
		except Exception:
			pass


def resolve_authenticated_session_user(**kwargs):
	"""Resolves authenticated user identity from explicit API token (never from Frappe Desk sid cookie on HTTP requests)."""
	data = extract_request_data(kwargs) if hasattr(frappe, "local") else {}
	req_token = extract_token_from_request(data=data, **kwargs)
	if req_token:
		resolved = resolve_token_or_session(req_token)
		if not resolved or resolved == "Guest":
			return None, True
		return resolved, True

	# On HTTP requests without an explicit API token, never fall back to Frappe Desk session user
	if hasattr(frappe, "request") and frappe.request:
		return None, False

	sess_user = getattr(frappe.session, "user", None)
	if not sess_user or sess_user == "Guest":
		return None, False
	return sess_user, False


def check_admin_permission(resource_name="this administrative resource", **kwargs):
	"""
	Verifies that the current session belongs to an Administrator or a sub-admin
	with CRUD access for the requested resource module.
	"""
	sess_user, _ = resolve_authenticated_session_user(**kwargs)

	if sess_user and sess_user != "Guest":
		resolved_user = _resolve_user_doc_name(sess_user) or sess_user
		if resolved_user != "Administrator":
			enabled_val = frappe.db.get_value("User", resolved_user, "enabled")
			if enabled_val is not None and cint(enabled_val) == 0:
				frappe.local.response["http_status_code"] = 403
				return {
					"status": "forbidden",
					"message": "Your account has been disabled. Please contact an administrator.",
				}

		if is_admin_user(resolved_user):
			return None

		req_module = RESOURCE_MODULE_MAP.get(str(resource_name or "").strip().lower())
		if req_module:
			if isinstance(req_module, (tuple, list, set)):
				if any(has_module_access(resolved_user, m) for m in req_module):
					return None
			elif has_module_access(resolved_user, req_module):
				return None

		frappe.local.response["http_status_code"] = 403
		return {
			"status": "forbidden",
			"message": f"Access Denied: You do not have permission to access {resource_name}!",
		}

	frappe.local.response["http_status_code"] = 401
	return {
		"status": "unauthorized",
		"is_logged_in": False,
		"user": "Guest",
		"message": f"Authentication required! Please log in as an Administrator to access {resource_name}.",
	}


def logout(**kwargs):
	"""
	Logs out the current session user, revokes token, and clears authentication cookies.
	"""
	data = extract_request_data(kwargs) if hasattr(frappe, "local") else {}
	sess_user = getattr(frappe.session, "user", "Guest")
	req_token = extract_token_from_request(data=data, **kwargs)

	target_user = sess_user if (sess_user and sess_user != "Guest") else None
	if not target_user and req_token:
		target_user = resolve_token_or_session(req_token)

	if not target_user:
		target_user = data.get("user") or data.get("email") or kwargs.get("user") or kwargs.get("email")

	# If neither an active token nor a logged-in user was provided, reject with a clear 400 error
	if not req_token and (not target_user or target_user == "Guest"):
		frappe.local.response["http_status_code"] = 400
		return {
			"status": "error",
			"message": "No active session found to log out.",
			"logged_out_user": None,
		}

	# Also check cookie sid and session sid
	cookie_sid = None
	if hasattr(frappe, "request") and frappe.request and hasattr(frappe.request, "cookies"):
		cookie_sid = frappe.request.cookies.get("sid")
	sess_sid = getattr(getattr(frappe, "session", None), "sid", None)

	# Revoke token from Redis and MariaDB
	revoke_auth_token(token_or_sid=req_token, user=target_user)
	if cookie_sid and cookie_sid != req_token:
		revoke_auth_token(token_or_sid=cookie_sid)
	if sess_sid and sess_sid != req_token and sess_sid != cookie_sid:
		revoke_auth_token(token_or_sid=sess_sid)

	try:
		if hasattr(frappe.local, "login_manager") and frappe.local.login_manager:
			frappe.local.login_manager.logout()
	except Exception:
		pass

	if hasattr(frappe.local, "cookie_manager"):
		try:
			frappe.local.cookie_manager.delete_cookie("sid")
			frappe.local.cookie_manager.delete_cookie("user_id")
			frappe.local.cookie_manager.delete_cookie("system_user")
			frappe.local.cookie_manager.delete_cookie("full_name")
		except Exception:
			pass

	frappe.set_user("Guest")
	if hasattr(frappe, "session"):
		frappe.session.user = "Guest"
		frappe.session.sid = ""
	if hasattr(frappe.local, "session"):
		frappe.local.session.user = "Guest"
		frappe.local.session.sid = ""

	logged_out = target_user or "Guest"
	return {
		"status": "success",
		"message": f"Successfully logged out {logged_out}",
		"logged_out_user": logged_out,
	}


def get_authenticated_user(data=None, **kwargs):
	"""
	Returns the authenticated user email if an active session or token exists.
	Supports: Bearer token, X-Auth-Token, token header/param, sid, or cookie.
	Prioritizes explicit token in request/headers/kwargs. If an explicit token is passed
	and is invalid/revoked, strictly returns None (does not fall back to cookie).
	Returns None if Guest or unauthenticated.
	"""
	tok = extract_token_from_request(data=data, **kwargs)
	if tok:
		resolved = resolve_token_or_session(tok)
		if resolved and resolved != "Guest":
			return resolved
		return None

	sess_user = getattr(frappe.session, "user", None)
	if sess_user and sess_user != "Guest":
		return sess_user

	return None


@handle_api_errors("ConnectFest Profile Fetch Error")
def get_current_user_profile(**kwargs):
	"""
	Unified Attendee & User Profile API (Single Source of Truth).
	Returns ALL user identity, role, stall booking, payment status, and digital pass details.
	Strictly requires authentication (Guests not allowed).
	Prevents IDOR: Users can only see their own profile.
	"""
	data = extract_request_data(kwargs)

	# If client provided an explicit token, validate it strictly
	req_token = extract_token_from_request(data=data, **kwargs)
	if req_token:
		resolved = resolve_token_or_session(req_token)
		if not resolved or resolved == "Guest":
			frappe.local.response["http_status_code"] = 401
			return {
				"status": "unauthorized",
				"is_logged_in": False,
				"verified": False,
				"user": "Guest",
				"message": "Authentication required! Your token has expired or has been logged out. Please log in again.",
			}
		sess_user = resolved
		frappe.set_user(resolved)
	elif hasattr(frappe, "request") and frappe.request:
		# Never auto-login to website /me using Frappe Desk browser session
		sess_user = None
	else:
		sess_user = getattr(frappe.session, "user", None)

	if not sess_user or sess_user == "Guest":
		frappe.local.response["http_status_code"] = 401
		return {
			"status": "unauthorized",
			"is_logged_in": False,
			"verified": False,
			"user": "Guest",
			"message": "Authentication required! Please log in with OTP or credentials to view your profile and bookings.",
		}

	# Prevent IDOR: Disallow peeking into another user's profile
	target_user = sess_user
	requested_email = (data.get("email") or data.get("user_email") or "").strip().lower()
	if requested_email and requested_email != sess_user.lower():
		if not is_admin_user(sess_user):
			frappe.local.response["http_status_code"] = 403
			return {
				"status": "forbidden",
				"verified": False,
				"message": "Access Denied: You are not authorized to view another attendee's personal data!",
			}
		target_user = requested_email

	user_vals = frappe.db.get_value("User", target_user, ["full_name", "mobile_no", "phone", "user_image"], as_dict=True)
	if user_vals:
		user_full_name = (user_vals.get("full_name") or "").strip()
		user_roles = [r for r in frappe.get_roles(target_user) if r not in ("All", "Guest")]
		user_mobile = (user_vals.get("mobile_no") or user_vals.get("phone") or "").strip()
		user_image = (user_vals.get("user_image") or "").strip()
	else:
		user_full_name = ""
		user_roles = ["Website User"]
		user_mobile = ""
		user_image = ""

	is_admin = is_admin_user(target_user)
	is_scanner = is_scanner_user(target_user)

	# Fetch all stall booking details (Exhibitor)
	has_exh_pass_col = frappe.db.has_column("ConnectFest Registration", "exhibitor_pass_url") if hasattr(frappe, "db") and frappe.db else True
	has_ref_col = frappe.db.has_column("ConnectFest Registration", "referral_code") if hasattr(frappe, "db") and frappe.db else False
	exh_pass_col_sql = (", exhibitor_pass_url, pass_2_pass_url" if has_exh_pass_col else "") + (", referral_code" if has_ref_col else "")
	stalls_raw = frappe.db.sql(f"""
		SELECT name, registration_id, full_name, company_name, company_logo, location,
		       is_bni_member, region_name, chapter_name, industry, segment, source_of_info,
		       email, mobile_no, stall_number, stall_category, amount, payment_status,
		       payment_mode, razorpay_order_id, razorpay_payment_id, payment_date, creation, modified,
		       bill, gst, pass_code, qr_payload, checked_in, checked_in_at, checked_in_by,
		       pass_1_image, pass_2_name, pass_2_image, pass_2_mobile, pass_2_email,
		       pass_2_pass_code, pass_2_qr_payload, pass_2_checked_in, pass_2_checked_in_at, pass_2_checked_in_by
		       {exh_pass_col_sql}
		FROM `tabConnectFest Registration`
		WHERE (email = %s OR (mobile_no = %s AND %s != ''))
		ORDER BY creation ASC
	""", (target_user, user_mobile, user_mobile), as_dict=True)

	# Fetch visitor pass details (Visitor)
	has_pass_col = frappe.db.has_column("ConnectFest Visitor Registration", "visitor_image_pass") if hasattr(frappe, "db") and frappe.db else True
	has_vis_src_col = frappe.db.has_column("ConnectFest Visitor Registration", "source_of_info") if hasattr(frappe, "db") and frappe.db else True
	pass_col_sql = (", visitor_image_pass" if has_pass_col else "") + (", source_of_info" if has_vis_src_col else "")
	visitors_raw = frappe.db.sql(f"""
		SELECT name, registration_id, full_name, company_name, visitor_image {pass_col_sql}, email, mobile_no, which_day, pass_code,
		       qr_payload, status, checked_in, checked_in_at, creation, area_of_interest
		FROM `tabConnectFest Visitor Registration`
		WHERE (email = %s OR (mobile_no = %s AND %s != ''))
		ORDER BY creation ASC
	""", (target_user, user_mobile, user_mobile), as_dict=True)

	# Fetch event pass details (BNI Event)
	has_event_col = frappe.db.has_column("ConnectFest BNI Event Registration", "event_pass_url") if hasattr(frappe, "db") and frappe.db else True
	has_event_photo_col = frappe.db.has_column("ConnectFest BNI Event Registration", "photo") if hasattr(frappe, "db") and frappe.db else True
	event_col_sql = (", event_pass_url" if has_event_col else "") + (", photo" if has_event_photo_col else "")
	events_raw = frappe.db.sql(f"""
		SELECT name, registration_id, full_name, company_name, email, mobile_no,
		       event_name, chapter_name, region_name, location, industry, segment,
		       pass_code, qr_payload, status, checked_in, checked_in_at, creation, modified
		       {event_col_sql}
		FROM `tabConnectFest BNI Event Registration`
		WHERE (email = %s OR (mobile_no = %s AND %s != ''))
		ORDER BY creation ASC
	""", (target_user, user_mobile, user_mobile), as_dict=True)

	# Authoritative Name: Always display the exact full_name collected during ConnectFest Registration!
	reg_name = None
	for s in stalls_raw:
		if s.get("full_name") and s.get("full_name").strip() and "@" not in s.get("full_name"):
			reg_name = s.get("full_name").strip()
			break
	if not reg_name:
		for v in visitors_raw:
			if v.get("full_name") and v.get("full_name").strip() and "@" not in v.get("full_name"):
				reg_name = v.get("full_name").strip()
				break
	if not reg_name:
		for e in events_raw:
			if e.get("full_name") and e.get("full_name").strip() and "@" not in e.get("full_name"):
				reg_name = e.get("full_name").strip()
				break

	if reg_name:
		user_full_name = reg_name
	elif not user_full_name or "@" in user_full_name:
		user_full_name = target_user.split("@")[0].replace(".", " ").replace("_", " ").title()

	# Sync authoritative ConnectFest Registration full_name to tabUser
	if user_full_name and target_user and frappe.db.exists("User", target_user):
		try:
			curr_u_fn = (frappe.db.get_value("User", target_user, "full_name") or "").strip()
			if curr_u_fn != user_full_name:
				names = user_full_name.split(" ", 1)
				frappe.db.set_value("User", target_user, {
					"first_name": names[0],
					"last_name": names[1] if len(names) > 1 else "",
					"full_name": user_full_name
				}, update_modified=False)
				frappe.db.commit()
		except Exception:
			pass

	role_type = "Administrator" if is_admin else ("Exhibitor" if stalls_raw else ("Visitor" if visitors_raw else ("Event Attendee" if events_raw else "Attendee")))

	# Resolve user_mobile if not already set on User doctype
	if not user_mobile:
		if stalls_raw and stalls_raw[0].get("mobile_no"):
			user_mobile = stalls_raw[0].get("mobile_no").strip()
		elif visitors_raw and visitors_raw[0].get("mobile_no"):
			user_mobile = visitors_raw[0].get("mobile_no").strip()
		elif events_raw and events_raw[0].get("mobile_no"):
			user_mobile = events_raw[0].get("mobile_no").strip()
		else:
			reg_m = (
				frappe.db.get_value("ConnectFest Registration", {"email": target_user}, "mobile_no")
				or frappe.db.get_value("ConnectFest Visitor Registration", {"email": target_user}, "mobile_no")
				or frappe.db.get_value("ConnectFest BNI Event Registration", {"email": target_user}, "mobile_no")
			)
			if reg_m:
				user_mobile = reg_m.strip()

	# Business details from primary registration
	primary_reg = stalls_raw[0] if stalls_raw else None
	primary_event = events_raw[0] if events_raw else None
	company_name = (primary_reg.company_name if primary_reg else (primary_event.company_name if primary_event else "")) or ""
	company_logo = format_full_url((primary_reg.company_logo if primary_reg else "") or "")
	location = (primary_reg.location if primary_reg else (primary_event.location if primary_event else "")) or ""
	industry = (primary_reg.industry if primary_reg else (primary_event.industry if primary_event else "")) or ""
	segment = (primary_reg.segment if primary_reg else (primary_event.segment if primary_event else "")) or ""

	# Dynamic BNI Membership Check: 1 if current user is verified BNI member, else 0
	from connectfest.services.bni_members import is_valid_bni_member, get_non_bni_extra_percentage
	user_is_bni = False
	if user_mobile or target_user:
		user_is_bni, _ = is_valid_bni_member(mobile_no=user_mobile, email=target_user, name=user_full_name)
	if not user_is_bni and primary_reg and cint(primary_reg.get("is_bni_member")):
		user_is_bni = True
	is_bni_member = 1 if user_is_bni else 0

	# non_bni_extra_percentage: 0.0 if user is BNI member (no extra surcharge), else admin configured % (e.g. 20.0)
	admin_extra_pct = get_non_bni_extra_percentage()
	non_bni_extra_percentage = 0.0 if user_is_bni else admin_extra_pct
	region_name = (primary_reg.region_name if primary_reg else (primary_event.region_name if primary_event else "")) or ""
	chapter_name = (primary_reg.chapter_name if primary_reg else (primary_event.chapter_name if primary_event else "")) or ""
	source_of_info = (primary_reg.source_of_info if primary_reg else (visitors_raw[0].get("source_of_info") if visitors_raw else "")) or ""
	bill = (primary_reg.get("bill") if primary_reg else "") or ""
	gst = (primary_reg.get("gst") if primary_reg else "") or ""

	stalls = []
	pending_registrations = []
	for sb in stalls_raw:
		if not sb.stall_number:
			pending_registrations.append({
				"registration_id": sb.registration_id,
				"status": "Registered",
				"booking_status": "Stall Not Selected",
				"next_action": "select_stall",
				"created_at": str(sb.creation),
			})
			continue

		stall_doc = None
		if frappe.db.exists("ConnectFest Stall", sb.stall_number):
			stall_doc = frappe.get_doc("ConnectFest Stall", sb.stall_number)

		tier_name = sb.stall_category or (stall_doc.tier if stall_doc else "")
		zone_map = {
			"Silver": "Zone D - East Pavilions",
			"Premium": "Zone C - Center Aisles",
			"Standard": "Zone B - West Aisles",
			"Regular": "Zone E - South Entrance Corridor",
		}
		zone = zone_map.get(tier_name) if tier_name else None
		is_paid = (sb.payment_status == "Paid")
		pay_mode = sb.get("payment_mode") or ("Cash" if (sb.get("razorpay_payment_id") or "").startswith("CASH") else ("Online" if is_paid else "N/A"))
		status_desc = "Confirmed" if is_paid else "Awaiting Payment"

		# Exhibitor Pass Badge Image is strictly for PAID and BOOKED stalls
		raw_exh_pass = sb.get("exhibitor_pass_url") or ""
		if is_paid and sb.stall_number and not raw_exh_pass:
			try:
				from connectfest.services.exhibitor_badge import generate_exhibitor_badge_image
				raw_exh_pass = generate_exhibitor_badge_image(sb, pass_index=1)
				if raw_exh_pass and frappe.db.has_column("ConnectFest Registration", "exhibitor_pass_url"):
					frappe.db.set_value("ConnectFest Registration", sb.get("name"), "exhibitor_pass_url", raw_exh_pass)
					frappe.db.commit()
			except Exception:
				pass

		p1_code = sb.get("pass_code") or sb.registration_id
		sb_mod = sb.get("modified")
		sb_mod_ts = int(sb_mod.timestamp()) if (sb_mod and hasattr(sb_mod, "timestamp")) else int(now_datetime().timestamp())
		p1_badge_url = f"{format_full_url(raw_exh_pass)}?v={sb_mod_ts}" if (is_paid and sb.stall_number and raw_exh_pass) else ""
		from connectfest.services.notifications import get_base_url
		base_url = get_base_url()
		p1_dl_url = f"{base_url}/api/method/connectfest.api.download_exhibitor_badge?code={urllib.parse.quote(str(p1_code))}" if (is_paid and sb.stall_number and raw_exh_pass) else ""

		stalls.append({
			"registration_id": sb.registration_id,
			"stall_number": sb.stall_number,
			"stall_category": tier_name,
			"tier": tier_name,
			"zone": zone,
			"dimensions": (stall_doc.dimensions if stall_doc else "") or "3 x 3 m",
			"amount": flt(sb.amount),
			"payment_status": sb.payment_status or "Pending",
			"payment_mode": pay_mode,
			"referral_code": sb.get("referral_code") or None,
			"has_paid": is_paid,
			"has_selected_stall": True,
			"next_action": "view_badge" if is_paid else "proceed_to_payment",
			"exhibitor_pass_url": p1_badge_url,
			"razorpay_payment_id": sb.razorpay_payment_id,
			"razorpay_order_id": sb.razorpay_order_id,
			"payment_date": str(sb.payment_date or sb.creation) if is_paid else None,
			"booking_status": status_desc,
			"created_at": str(sb.creation),
		})

	exhibitor_passes = []
	for sb in stalls_raw:
		if sb.payment_status == "Paid" and sb.stall_number:
			chk_ex = cint(sb.get("checked_in") or 0)
			stall_doc = None
			if frappe.db.exists("ConnectFest Stall", sb.stall_number):
				stall_doc = frappe.get_doc("ConnectFest Stall", sb.stall_number)
			tier_name = sb.stall_category or (stall_doc.tier if stall_doc else "")
			zone_map = {
				"Silver": "Zone D - East Pavilions",
				"Premium": "Zone C - Center Aisles",
				"Standard": "Zone B - West Aisles",
				"Regular": "Zone E - South Entrance Corridor",
			}
			zone = zone_map.get(tier_name) if tier_name else None
			pay_mode = sb.get("payment_mode") or ("Cash" if (sb.get("razorpay_payment_id") or "").startswith("CASH") else "Online")

			# Ensure Exhibitor Pass 1 Badge Image
			raw_exh_pass = sb.get("exhibitor_pass_url") or ""
			if not raw_exh_pass:
				try:
					from connectfest.services.exhibitor_badge import generate_exhibitor_badge_image
					raw_exh_pass = generate_exhibitor_badge_image(sb, pass_index=1)
					if raw_exh_pass and frappe.db.has_column("ConnectFest Registration", "exhibitor_pass_url"):
						frappe.db.set_value("ConnectFest Registration", sb.get("name"), "exhibitor_pass_url", raw_exh_pass)
						frappe.db.commit()
				except Exception:
					pass
			p1_code = sb.get("pass_code") or sb.registration_id
			sb_mod = sb.get("modified")
			sb_mod_ts = int(sb_mod.timestamp()) if (sb_mod and hasattr(sb_mod, "timestamp")) else int(now_datetime().timestamp())
			p1_badge_url = f"{format_full_url(raw_exh_pass)}?v={sb_mod_ts}" if raw_exh_pass else ""
			from connectfest.services.notifications import get_base_url
			base_url = get_base_url()
			p1_dl_url = f"{base_url}/api/method/connectfest.api.download_exhibitor_badge?code={urllib.parse.quote(str(p1_code))}"

			# Pass 1: Primary Exhibitor Pass
			p1 = {
				"pass_index": 1,
				"pass_number": 1,
				"pass_title": "Primary Exhibitor Pass",
				"pass_type": "exhibitor_pass",
				"pass_code": p1_code,
				"registration_id": sb.registration_id,
				"full_name": (sb.full_name if (sb.full_name and "@" not in sb.full_name) else user_full_name),
				"company_name": sb.company_name or company_name,
				"company_logo": format_full_url(sb.company_logo or company_logo),
				"visitor_image": format_full_url(sb.get("pass_1_image") or user_image or sb.company_logo or company_logo),
				"image": format_full_url(sb.get("pass_1_image") or user_image or sb.company_logo or company_logo),
				"exhibitor_pass_url": p1_badge_url,
				"location": sb.location or location,
				"stall_number": sb.stall_number,
				"stall_category": tier_name,
				"tier": tier_name,
				"zone": zone,
				"dimensions": (stall_doc.dimensions if stall_doc else "") or "3 x 3 m",
				"access": "EXHIBITOR - BOTH DAYS & SETUP",
				"which_day": "Both days",
				"payment_status": "Paid",
				"payment_mode": pay_mode,
				"qr_payload": sb.get("qr_payload") or f"CONNECTFEST2027:EXHIBITOR:{sb.stall_number}:{sb.get('pass_code') or sb.registration_id}:{sb.email or target_user}",
				"is_assigned": True,
				"status": "Checked In" if chk_ex else "Confirmed",
				"checked_in": chk_ex,
				"is_attended": bool(chk_ex),
				"checked_in_at": str(sb.get("checked_in_at") or "") if chk_ex else None,
				"checked_in_by": sb.get("checked_in_by") if chk_ex else None,
				"venue": "Chennai Trade Centre, Nandambakkam",
				"dates": "20 & 21 Feb 2027",
				"created_at": str(sb.creation),
			}
			exhibitor_passes.append(p1)

			# Pass 2: Co-Exhibitor Pass (Friend / Booth Staff)
			chk_p2 = cint(sb.get("pass_2_checked_in") or 0)
			p2_name = (sb.get("pass_2_name") or "").strip()
			is_p2_assigned = bool(p2_name)
			p2_code = (sb.get("pass_2_pass_code") or "").strip() if is_p2_assigned else None
			if is_p2_assigned and not p2_code:
				p2_code = f"{sb.registration_id}-P2"
			p2_qr = (sb.get("pass_2_qr_payload") or "").strip() if is_p2_assigned else None
			if is_p2_assigned and not p2_qr and p2_code:
				p2_qr = f"CONNECTFEST2027:EXHIBITOR:{sb.stall_number}:{p2_code}:{sb.get('pass_2_email') or sb.email or target_user}"

			# Ensure Exhibitor Pass 2 Badge Image
			raw_p2_pass = sb.get("pass_2_pass_url") or ""
			if is_p2_assigned and not raw_p2_pass:
				try:
					from connectfest.services.exhibitor_badge import generate_exhibitor_badge_image
					raw_p2_pass = generate_exhibitor_badge_image(sb, pass_index=2)
					if raw_p2_pass and frappe.db.has_column("ConnectFest Registration", "pass_2_pass_url"):
						frappe.db.set_value("ConnectFest Registration", sb.get("name"), "pass_2_pass_url", raw_p2_pass)
						frappe.db.commit()
				except Exception:
					pass
			p2_badge_url = f"{format_full_url(raw_p2_pass)}?v={sb_mod_ts}" if (is_p2_assigned and raw_p2_pass) else ""
			p2_dl_url = f"{base_url}/api/method/connectfest.api.download_exhibitor_badge?code={urllib.parse.quote(str(p2_code))}&pass_index=2" if is_p2_assigned else ""

			p2 = {
				"pass_index": 2,
				"pass_number": 2,
				"pass_title": "Co-Exhibitor Pass (Booth Staff)",
				"pass_type": "exhibitor_pass",
				"pass_code": p2_code,
				"registration_id": sb.registration_id,
				"full_name": p2_name or "Co-Exhibitor (Unassigned)",
				"visitor_image": format_full_url(sb.get("pass_2_image")) if is_p2_assigned else "",
				"image": format_full_url(sb.get("pass_2_image")) if is_p2_assigned else "",
				"exhibitor_pass_url": p2_badge_url,
				"mobile_no": sb.get("pass_2_mobile") or "" if is_p2_assigned else "",
				"email": sb.get("pass_2_email") or "" if is_p2_assigned else "",
				"company_name": sb.company_name or company_name,
				"company_logo": format_full_url(sb.company_logo or company_logo),
				"location": sb.location or location,
				"stall_number": sb.stall_number,
				"stall_category": tier_name,
				"tier": tier_name,
				"zone": zone,
				"dimensions": (stall_doc.dimensions if stall_doc else "") or "3 x 3 m",
				"access": "EXHIBITOR - BOTH DAYS & SETUP",
				"which_day": "Both days",
				"payment_status": "Paid",
				"payment_mode": pay_mode,
				"qr_payload": p2_qr,
				"is_assigned": is_p2_assigned,
				"status": "Checked In" if chk_p2 else ("Confirmed" if is_p2_assigned else "Unassigned"),
				"checked_in": chk_p2,
				"is_attended": bool(chk_p2),
				"checked_in_at": str(sb.get("pass_2_checked_in_at") or "") if chk_p2 else None,
				"checked_in_by": sb.get("pass_2_checked_in_by") if chk_p2 else None,
				"venue": "Chennai Trade Centre, Nandambakkam",
				"dates": "20 & 21 Feb 2027",
				"created_at": str(sb.creation),
			}
			exhibitor_passes.append(p2)

	visitor_passes = []
	for v in visitors_raw:
		raw_vis_img = v.get("visitor_image") or ""
		if raw_vis_img and ("/visitor_badges/" in raw_vis_img or "ConnectFest_Visitor_" in raw_vis_img):
			raw_vis_img = ""
		if not raw_vis_img and user_vals:
			u_img = (user_vals.get("user_image") or "").strip()
			if u_img and "/visitor_badges/" not in u_img and "ConnectFest_Visitor_" not in u_img:
				raw_vis_img = u_img

		raw_pass_img = v.get("visitor_image_pass") or ""
		if not raw_pass_img:
			try:
				from connectfest.services.visitor_badge import generate_visitor_badge_image
				generated_img = generate_visitor_badge_image(v)
				if generated_img:
					raw_pass_img = generated_img
					v["visitor_image_pass"] = raw_pass_img
					if frappe.db.has_column("ConnectFest Visitor Registration", "visitor_image_pass"):
						frappe.db.set_value("ConnectFest Visitor Registration", v.get("name"), "visitor_image_pass", raw_pass_img)
						frappe.db.commit()
			except Exception:
				pass

		vp_code = v.pass_code or v.registration_id
		v_mod = v.get("modified")
		mod_ts = int(v_mod.timestamp()) if (v_mod and hasattr(v_mod, "timestamp")) else int(now_datetime().timestamp())
		pass_img_url = f"{format_full_url(raw_pass_img or raw_vis_img)}?v={mod_ts}"
		visitor_passes.append({
			"registration_id": v.registration_id,
			"full_name": (v.full_name if (v.get("full_name") and "@" not in v.get("full_name")) else user_full_name),
			"company_name": v.get("company_name") or "",
			"pass_code": vp_code,
			"visitor_image": format_full_url(raw_vis_img) if raw_vis_img else "",
			"visitor_pass_url": pass_img_url,
			"which_day": v.which_day,
			"area_of_interest": v.get("area_of_interest") or "",
			"source_of_info": v.get("source_of_info") or "",
			"access": "BOTH DAYS" if v.which_day == "Both days" else str(v.which_day).upper(),
			"status": v.status or "Registered",
			"checked_in": int(v.checked_in or 0),
			"checked_in_at": str(v.checked_in_at or ""),
			"created_at": str(v.creation),
		})

	event_passes = []
	from connectfest.services.notifications import get_base_url
	b_url = get_base_url()
	for e in events_raw:
		chk_in = cint(e.get("checked_in") or 0)
		e_code = e.pass_code or e.registration_id or e.name
		raw_ev_pass = e.get("event_pass_url") or ""
		if not raw_ev_pass:
			try:
				from connectfest.services.event_badge import generate_event_badge_image
				raw_ev_pass = generate_event_badge_image(e)
				if raw_ev_pass and frappe.db.has_column("ConnectFest BNI Event Registration", "event_pass_url"):
					frappe.db.set_value("ConnectFest BNI Event Registration", e.get("name"), "event_pass_url", raw_ev_pass)
					frappe.db.commit()
			except Exception:
				pass
		e_mod = e.get("modified")
		e_mod_ts = int(e_mod.timestamp()) if (e_mod and hasattr(e_mod, "timestamp")) else int(now_datetime().timestamp())
		ev_pass_url = f"{format_full_url(raw_ev_pass)}?v={e_mod_ts}" if raw_ev_pass else f"{b_url}/files/ConnectFest_Pass_QR_{e_code}.png"
		event_passes.append({
			"registration_id": e.registration_id or e.name,
			"full_name": (e.full_name if (e.get("full_name") and "@" not in e.get("full_name")) else user_full_name),
			"pass_code": e.pass_code,
			"event_name": e.event_name or "ConnectFest BNI Events 2027",
			"company_name": e.company_name or "",
			"chapter_name": e.chapter_name or "",
			"region_name": e.region_name or "",
			"location": e.location or "",
			"industry": e.industry or "",
			"segment": e.segment or "",
			"photo": format_full_url(e.get("photo")) if e.get("photo") else "",
			"event_pass_url": ev_pass_url,
			"status": e.status or ("Checked In" if chk_in else "Registered"),
			"checked_in": chk_in,
			"is_attended": bool(chk_in),
			"attended": chk_in,
			"checked_in_at": str(e.checked_in_at or "") if chk_in else None,
			"attended_at": str(e.checked_in_at or "") if chk_in else None,
			"created_at": str(e.creation),
		})

	stall_booking = stalls[0] if stalls else None
	total_amount = sum(flt(s.get("amount", 0.0)) for s in stalls)
	total_amount_paid = sum(flt(s.get("amount", 0.0)) for s in stalls if s.get("has_paid"))
	all_stalls_paid = bool(stalls and all(s.get("has_paid") for s in stalls))

	raw_user_img = (user_vals.get("user_image") if user_vals else "") or ""
	if "/visitor_badges/" in raw_user_img:
		raw_user_img = ""

	perm_summary = get_user_permissions_summary(target_user)
	user_roles = perm_summary["roles"]
	if role_type == "Attendee" and (perm_summary["is_sub_admin"] or perm_summary["is_scanner"]) and perm_summary["role_labels"]:
		role_type = perm_summary["role_labels"][0]

	res = {
		"status": "success",
		"is_logged_in": True,
		"verified": True,
		"user": target_user,
		"email": target_user,
		"full_name": user_full_name,
		"mobile_no": user_mobile,
		"user_image": format_full_url(raw_user_img),
		"access": perm_summary["access"],
		"role_type": role_type,
		"is_admin": is_admin,
		"is_super_admin": is_admin,
		"is_sub_admin": perm_summary["is_sub_admin"],
		"has_admin_access": perm_summary["has_admin_access"],
		"is_scanner": perm_summary["is_scanner"],
		"referral_code_generate": bool(is_admin or perm_summary["permissions"].get("referral")),
		"can_scan_leads": bool(any(s.get("has_paid") and s.get("stall_number") for s in stalls)),

		# Business / Attendee Profile
		"company_name": company_name or (visitor_passes[0]["company_name"] if visitor_passes else ""),
		"company_logo": company_logo,
		"location": location,
		"industry": industry,
		"segment": segment,
		"is_bni_member": is_bni_member,
		"claimed_bni_member": cint(primary_reg.get("claimed_bni_member", 0)) if primary_reg else 0,
		"non_bni_extra_percentage": non_bni_extra_percentage,
		"region_name": region_name,
		"chapter_name": chapter_name,
		"source_of_info": source_of_info,
		"bill": bill,
		"gst": gst,

		# Single Comprehensive Stall Booking Object & Multi-Stall Support
		"has_stall_booking": bool(stalls),
		"has_pending_selection": bool(pending_registrations and not stalls),
		"can_book_stall": True if is_admin else (False if ((visitor_passes or event_passes) and not stalls_raw) else True),
		"total_stalls": len(stalls),
		"stall_numbers": [s["stall_number"] for s in stalls if s.get("stall_number")],
		"total_amount": total_amount,
		"total_amount_paid": total_amount_paid,
		"all_stalls_paid": all_stalls_paid,
		"stall_booking": stall_booking,
		"stalls": stalls,

		# Exhibitor Passes
		"has_exhibitor_pass": bool(exhibitor_passes),
		"exhibitor_passes": exhibitor_passes,
		"total_exhibitor_passes": len(exhibitor_passes),
		"max_exhibitor_passes_per_stall": 2,

		# Visitor Passes
		"has_visitor_pass": bool(visitor_passes),
		"visitor_passes": visitor_passes,

		# Event Passes (BNI Events)
		"has_event_pass": bool(event_passes),
		"event_passes": event_passes,

		# Venue & Dates
		"venue": "Chennai Trade Centre, Nandambakkam",
		"dates": "20 & 21 Feb 2027",
	}

	# Include active token in profile response for client-side persistence
	req_tok = extract_token_from_request(data=data, **kwargs) or getattr(frappe.session, "sid", None)
	if req_tok and req_tok != "Guest":
		res["x_auth_token"] = req_tok
		res["token"] = req_tok

	if hasattr(frappe, "local") and hasattr(frappe.local, "response"):
		frappe.local.response["http_status_code"] = 200
	return res


def login_attendee(email=None, mobile_no=None, password=None, **kwargs):
	"""
	Allows attendees (Exhibitors and Visitors) to log in with credentials or email/phone lookup.
	Establishes Frappe session and returns their booking details and digital passes.
	"""
	from connectfest.services.passes import get_my_dashboard
	try:
		data = extract_request_data(kwargs)
		usr = (email or data.get("email") or data.get("usr") or "").strip().lower()
		mob = (mobile_no or data.get("mobile_no") or data.get("phone") or "").strip()
		pwd = (password or data.get("pwd") or data.get("password") or "").strip()

		# If mobile is provided instead of email, resolve email from registrations or user doctype
		if not usr and mob:
			user_email = frappe.db.get_value("ConnectFest Registration", {"mobile_no": mob}, "email")
			if not user_email:
				user_email = frappe.db.get_value("ConnectFest Visitor Registration", {"mobile_no": mob}, "email")
			if not user_email:
				user_email = frappe.db.get_value("ConnectFest BNI Event Registration", {"mobile_no": mob}, "email")
			if not user_email:
				user_email = frappe.db.get_value("User", {"phone": mob}, "name") or frappe.db.get_value("User", {"mobile_no": mob}, "name")
			if user_email:
				usr = user_email.strip().lower()

		if not usr and not mob:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "Email address or Mobile Number is required"}

		# Strictly block disabled users
		target_check_email = usr
		if not target_check_email and mob:
			target_check_email = frappe.db.get_value("ConnectFest Registration", {"mobile_no": mob}, "email") or frappe.db.get_value("ConnectFest Visitor Registration", {"mobile_no": mob}, "email")
		if target_check_email and frappe.db.exists("User", target_check_email):
			if not cint(frappe.db.get_value("User", target_check_email, "enabled")):
				frappe.local.response["http_status_code"] = 403
				return {
					"status": "disabled",
					"message": "This account has been disabled by the Administrator. Access denied.",
				}

		otp = str(data.get("otp") or data.get("code") or "").strip()
		if otp and mob:
			from connectfest.services.otp import verify_otp
			return verify_otp(mobile_no=mob, otp=otp)
		if otp and usr:
			from connectfest.services.otp import verify_email_otp
			return verify_email_otp(email=usr, otp=otp)

		if not pwd:
			frappe.local.response["http_status_code"] = 401
			return {"status": "unauthorized", "message": "OTP or password is required to log in."}

		if not usr:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "Email address or Mobile Number is required"}

		pwd_blocked, pwd_mins = _check_password_lockout(f"att:{usr}")
		if pwd_blocked:
			frappe.local.response["http_status_code"] = 429
			return {"status": "error", "message": f"Too many failed login attempts. Try again in {pwd_mins} minute(s)."}

		user_lookup = _resolve_user_doc_name(usr)
		if not user_lookup or not frappe.db.exists("User", user_lookup):
			_record_password_failure(f"att:{usr}")
			frappe.local.response["http_status_code"] = 401
			return {"status": "error", "message": "Invalid email or password"}
		try:
			from frappe.utils.password import check_password
			check_password(user_lookup, pwd)
		except Exception:
			is_now_blocked, mins_left, _ = _record_password_failure(f"att:{usr}")
			if is_now_blocked:
				frappe.local.response["http_status_code"] = 429
				return {"status": "error", "message": f"Too many failed login attempts. Try again in {mins_left} minute(s)."}
			frappe.local.response["http_status_code"] = 401
			return {"status": "error", "message": "Invalid email or password"}
		_clear_password_failures(f"att:{usr}")

		perm_summary = get_user_permissions_summary(usr) if usr else get_user_permissions_summary(None)
		tok_role = (
			"admin" if perm_summary["is_super_admin"]
			else ("sub_admin" if perm_summary["is_sub_admin"] else ("scanner" if perm_summary["is_scanner"] else "Attendee"))
		)
		auth_token = None
		if usr:
			auth_token = generate_auth_token(usr, role_type=tok_role)

		dash = get_my_dashboard(email=usr, mobile_no=mob)
		return {
			"status": "success",
			"message": "Login successful",
			"user": usr or mob,
			"x_auth_token": auth_token,
			"roles": perm_summary["roles"],
			"role_labels": perm_summary["role_labels"],
			"access": perm_summary["access"],
			"allowed_modules": perm_summary["allowed_modules"],
			"scanner_access": perm_summary["scanner_access"],
			"permissions": perm_summary["permissions"],
			"is_admin": perm_summary["is_super_admin"],
			"is_sub_admin": perm_summary["is_sub_admin"],
			"has_admin_access": perm_summary["has_admin_access"],
			"is_scanner": perm_summary["is_scanner"],
			"dashboard": dash,
		}
	except Exception as e:
		return log_and_return_error("ConnectFest Login Error", e)


def _check_password_lockout(identifier):
	"""Checks if password login is temporarily locked due to brute-force failures."""
	from connectfest.services.otp import is_otp_blocked
	return is_otp_blocked(f"pwd:{identifier}")


def _record_password_failure(identifier):
	"""Increments password brute-force counter; blocks account for 10m/30m after 5 failures."""
	from connectfest.services.otp import increment_failed_attempts, trigger_block, MAX_OTP_ATTEMPTS
	attempts = increment_failed_attempts(f"pwd:{identifier}")
	if attempts >= MAX_OTP_ATTEMPTS:
		mins = trigger_block(f"pwd:{identifier}")
		return True, mins, 0
	return False, 0, MAX_OTP_ATTEMPTS - attempts


def _clear_password_failures(identifier):
	from connectfest.services.otp import clear_failed_attempts
	clear_failed_attempts(f"pwd:{identifier}")


def staff_login(email=None, password=None, **kwargs):
	"""
	Password-based login for Admin-created Staff, Module Admins, and Pass Scanners.
	Requires mandatory email (or username) and password; enforces brute-force lockout after 5 attempts.
	"""
	try:
		data = extract_request_data(kwargs)
		usr = (email or data.get("email") or data.get("usr") or data.get("username") or "").strip().lower()
		pwd = (password if password is not None else (data.get("pwd") or data.get("password") or "")).strip()

		if not usr:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "Email is required for login"}
		if not pwd:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "Password is required for login"}

		blocked, mins_left = _check_password_lockout(usr)
		if blocked:
			frappe.local.response["http_status_code"] = 429
			return {"status": "error", "message": f"Too many failed login attempts. Try again in {mins_left} minute(s)."}

		actual_usr = _resolve_user_doc_name(usr)
		if not actual_usr or not frappe.db.exists("User", actual_usr):
			_record_password_failure(usr)
			frappe.local.response["http_status_code"] = 401
			return {"status": "error", "message": "Invalid email or password"}

		if actual_usr != "Administrator" and not cint(frappe.db.get_value("User", actual_usr, "enabled")):
			frappe.local.response["http_status_code"] = 403
			return {
				"status": "disabled",
				"message": "This account has been disabled by the Administrator. Access denied.",
			}

		try:
			from frappe.utils.password import check_password
			check_password(actual_usr, pwd)
		except (frappe.AuthenticationError, frappe.DoesNotExistError):
			is_now_blocked, mins_left, _ = _record_password_failure(usr)
			if is_now_blocked:
				frappe.local.response["http_status_code"] = 429
				return {"status": "error", "message": f"Too many failed login attempts. Try again in {mins_left} minute(s)."}
			frappe.local.response["http_status_code"] = 401
			return {"status": "error", "message": "Invalid email or password"}

		_clear_password_failures(usr)

		user_doc_vals = frappe.db.get_value("User", actual_usr, ["email", "full_name", "mobile_no", "phone"], as_dict=True) or {}
		user_email = (user_doc_vals.get("email") or actual_usr).strip()
		perm_summary = get_user_permissions_summary(actual_usr)
		role_tok = (
			"admin" if perm_summary["is_super_admin"]
			else ("sub_admin" if perm_summary["is_sub_admin"] else ("scanner" if perm_summary["is_scanner"] else "Attendee"))
		)
		auth_token = generate_auth_token(actual_usr, role_type=role_tok)

		role_type = (
			"Administrator" if perm_summary["is_super_admin"]
			else (perm_summary["role_labels"][0] if perm_summary["role_labels"] else "User")
		)

		return {
			"status": "success",
			"message": "Login successful",
			"user": user_email,
			"email": user_email,
			"full_name": user_doc_vals.get("full_name") or "",
			"mobile_no": user_doc_vals.get("mobile_no") or user_doc_vals.get("phone") or "",
			"x_auth_token": auth_token,
			"token": auth_token,
			"role_type": role_type,
			"is_admin": perm_summary["is_super_admin"],
			"roles": perm_summary["roles"],
		}
	except Exception as e:
		return log_and_return_error("ConnectFest Staff Login Error", e)


def user_login(email=None, password=None, **kwargs):
	"""Alias for staff_login."""
	return staff_login(email=email, password=password, **kwargs)


def admin_login(email=None, password=None, otp=None, **kwargs):
	"""
	Dedicated Secure Admin & Staff Login with Two-Factor Authentication (Password + 2FA OTP).
	Supports Super Admins, Module Sub-Admins, and Gate Scanners.
	"""
	import random
	try:
		data = extract_request_data(kwargs)
		usr = (email or data.get("email") or data.get("usr") or "").strip().lower()
		pwd = (password or data.get("pwd") or data.get("password") or "").strip()
		submitted_otp = str(otp or data.get("otp") or "").strip()

		if not usr:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "Admin Email or Username is required"}

		if not submitted_otp and not pwd:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "Admin Password is required"}

		# Step 1: Verify credentials
		actual_usr = frappe.db.get_value("User", {"name": usr}, "name") or frappe.db.get_value("User", {"email": usr}, "name")
		if not actual_usr and usr in ("admin", "administrator"):
			actual_usr = "Administrator"
		if not actual_usr or not frappe.db.exists("User", actual_usr):
			frappe.local.response["http_status_code"] = 401
			return {"status": "error", "message": "Invalid admin email or password"}
		usr = actual_usr

		if usr != "Administrator" and not cint(frappe.db.get_value("User", usr, "enabled")):
			frappe.local.response["http_status_code"] = 403
			return {
				"status": "disabled",
				"message": "This account has been disabled by the Administrator. Access denied.",
			}

		if pwd:
			pwd_blocked, pwd_mins = _check_password_lockout(usr.lower())
			if pwd_blocked:
				frappe.local.response["http_status_code"] = 429
				return {"status": "error", "message": f"Too many failed login attempts. Try again in {pwd_mins} minute(s)."}
			try:
				from frappe.utils.password import check_password
				check_password(usr, pwd)
				_clear_password_failures(usr.lower())
			except (frappe.AuthenticationError, frappe.DoesNotExistError):
				is_now_blocked, mins_left, _ = _record_password_failure(usr.lower())
				if is_now_blocked:
					frappe.local.response["http_status_code"] = 429
					return {"status": "error", "message": f"Too many failed login attempts. Try again in {mins_left} minute(s)."}
				frappe.local.response["http_status_code"] = 401
				return {"status": "error", "message": "Invalid admin email or password"}

		# Step 2: Strictly allow Super Admins only (block sub-admins/staff/scanners even with all module access)
		if not is_admin_user(usr):
			frappe.local.response["http_status_code"] = 403
			return {
				"status": "forbidden",
				"message": "Access Denied. Please log in using the Staff Login option."
			}

		from connectfest.services.otp import is_otp_blocked, increment_failed_attempts, clear_failed_attempts, trigger_block, MAX_OTP_ATTEMPTS

		# Check if account is temporarily locked
		blocked, mins_left = is_otp_blocked(usr)
		if blocked:
			frappe.local.response["http_status_code"] = 429
			unit = "minute" if mins_left == 1 else "minutes"
			return {
				"status": "error",
				"error_code": "ACCOUNT_TEMPORARILY_BLOCKED",
				"is_blocked": True,
				"message": f"Too many incorrect 2FA attempts. Admin portal is temporarily locked for {mins_left} {unit}.",
				"remaining_attempts": 0,
			}

		cache = frappe.cache()
		cache_key = cache.make_key(f"{OTP_CACHE_PREFIX}admin:{usr}")
		admin_email = frappe.db.get_value("User", usr, "email") or (usr if "@" in usr else None)

		# Step 3: Check 2FA OTP
		if not submitted_otp:
			# Generate 6-digit Admin 2FA OTP
			otp_code = f"{random.randint(100000, 999999)}"
			cache.setex(cache_key, 120, otp_code)  # 2 minutes expiry

			frappe.logger("connectfest").info(f"[ConnectFest Admin 2FA] OTP {otp_code} for admin {usr}")

			# Store in DocType ConnectFest OTP for MariaDB audit logging
			if admin_email:
				try:
					expires_at = frappe.utils.add_to_date(frappe.utils.now_datetime(), seconds=120)
					admin_mob = frappe.db.get_value("User", usr, "mobile_no") or frappe.db.get_value("User", usr, "phone") or ""
					otp_doc = frappe.get_doc({
						"doctype": "ConnectFest OTP",
						"email": admin_email,
						"mobile_no": admin_mob,
						"registered_user": usr,
						"otp": otp_code,
						"status": "Pending",
						"expires_at": expires_at,
					})
					otp_doc.flags.ignore_permissions = True
					otp_doc.flags.ignore_mandatory = True
					otp_doc.insert(ignore_permissions=True)
					frappe.db.commit()
				except Exception:
					frappe.log_error("ConnectFest Admin OTP Save Error", frappe.get_traceback())

			# Send OTP directly to Admin Email (synchronously with now=True so delivery errors are never silently swallowed)
			if not admin_email:
				frappe.local.response["http_status_code"] = 400
				return {
					"status": "error",
					"message": "No email address is configured for this admin account.",
				}

			from connectfest.services.otp import build_admin_2fa_html
			email_subject = f"{otp_code} is your ConnectFest Admin verification code"
			email_content = build_admin_2fa_html(otp_code, admin_user=usr, admin_email=admin_email, expiry_seconds=120)

			outgoing_acc = frappe.db.get_value(
				"Email Account",
				{"default_outgoing": 1},
				["email_id", "email_account_name", "name"],
				as_dict=True,
			) or frappe.db.get_value(
				"Email Account",
				{"enable_outgoing": 1},
				["email_id", "email_account_name", "name"],
				as_dict=True,
			)
			sender_str = None
			if outgoing_acc and outgoing_acc.get("email_id"):
				s_name = outgoing_acc.get("email_account_name") or outgoing_acc.get("name") or "ConnectFest"
				sender_str = f"{s_name} <{outgoing_acc.get('email_id')}>"

			try:
				sendmail_args = {
					"recipients": [admin_email],
					"subject": email_subject,
					"message": email_content,
					"now": True,
					"delayed": False,
					"x_priority": 1,
					"send_priority": 1,
				}
				if sender_str:
					sendmail_args["sender"] = sender_str

				q = frappe.sendmail(**sendmail_args)
				frappe.db.commit()

				if q and getattr(q, "name", None):
					q_info = frappe.db.get_value("Email Queue", q.name, ["status", "error"], as_dict=True)
					if q_info and q_info.get("status") == "Error":
						frappe.log_error(
							title=f"ConnectFest Admin 2FA Email Failed ({admin_email})",
							message=q_info.get("error") or "SMTP transmission error",
						)
						frappe.db.commit()
						frappe.local.response["http_status_code"] = 500
						return {
							"status": "error",
							"message": "Unable to send verification email. Please try again.",
						}
			except Exception:
				frappe.log_error("ConnectFest Admin 2FA Email Error", frappe.get_traceback())
				frappe.db.commit()
				frappe.local.response["http_status_code"] = 500
				return {
					"status": "error",
					"message": "Unable to send verification email. Please try again.",
				}

			return {
				"status": "otp_required",
				"message": "Admin credentials verified! 2FA OTP sent to registered admin email. Valid for 2 minutes.",
				"admin_user": usr,
				"expires_in": "2 minutes",
				"expires_in_seconds": 120,
			}

		# Verify OTP (constant-time compare)
		import hmac
		stored_otp = cache.get(cache_key)
		if isinstance(stored_otp, bytes):
			stored_otp = stored_otp.decode("utf-8")

		is_valid = bool(stored_otp and hmac.compare_digest(str(stored_otp), str(submitted_otp)))

		# Also check DB if cache miss
		if not is_valid and admin_email:
			db_rec = frappe.db.sql("""
				SELECT name, otp, expires_at FROM `tabConnectFest OTP`
				WHERE email = %s AND status = 'Pending' AND expires_at >= %s
				ORDER BY creation DESC LIMIT 1
			""", (admin_email, frappe.utils.now_datetime()), as_dict=True)
			if db_rec and hmac.compare_digest(str(db_rec[0].get("otp")).strip(), str(submitted_otp)):
				is_valid = True
				try:
					frappe.db.set_value("ConnectFest OTP", db_rec[0]["name"], {
						"status": "Verified",
						"verified_at": frappe.utils.now_datetime()
					})
					frappe.db.commit()
				except Exception:
					pass

		if not is_valid:
			attempts = increment_failed_attempts(usr)
			remaining = MAX_OTP_ATTEMPTS - attempts
			if remaining <= 0:
				duration_mins = trigger_block(usr)
				frappe.local.response["http_status_code"] = 429
				return {
					"status": "error",
					"error_code": "ACCOUNT_TEMPORARILY_BLOCKED",
					"is_blocked": True,
					"message": f"Too many incorrect 2FA attempts. Admin portal is temporarily locked for {duration_mins} minutes.",
					"remaining_attempts": 0,
				}
			frappe.local.response["http_status_code"] = 400
			if remaining == 1:
				msg = "Invalid or expired Admin 2FA OTP. You have 1 attempt remaining before your account is temporarily locked."
			else:
				msg = f"Invalid or expired Admin 2FA OTP. You have {remaining} attempts remaining."
			return {
				"status": "error",
				"error_code": "INVALID_OTP",
				"message": msg,
				"remaining_attempts": remaining,
			}

		clear_failed_attempts(usr)
		try:
			cache.delete(cache_key)
		except Exception:
			pass

		# Complete login - pure X-Auth-Token
		perm_summary = get_user_permissions_summary(usr)
		role_tok = (
			"admin" if perm_summary["is_super_admin"]
			else ("sub_admin" if perm_summary["is_sub_admin"] else ("scanner" if perm_summary["is_scanner"] else "Attendee"))
		)
		auth_token = generate_auth_token(usr, role_type=role_tok)
		return {
			"status": "success",
			"verified_2fa": True,
			"message": f"Admin 2FA Authentication successful. Welcome {usr}!",
			"admin_user": usr,
			"x_auth_token": auth_token,
			"is_admin": perm_summary["is_super_admin"],
			**perm_summary,
			"session_user": getattr(frappe.session, "user", "Guest"),
		}
	except Exception as e:
		return log_and_return_error("ConnectFest Admin Login Error", e)


def _format_staff_user_response(user_doc, perm_summary=None):
	"""Formats User record + RBAC summary for admin user management APIs."""
	ps = perm_summary or get_user_permissions_summary(user_doc.name)
	return {
		"name": user_doc.name,
		"email": user_doc.email or user_doc.name,
		"full_name": user_doc.full_name or "",
		"mobile_no": user_doc.mobile_no or "",
		"enabled": cint(user_doc.enabled),
		"is_active": bool(cint(user_doc.enabled)),
		**ps,
	}


def _apply_user_roles_and_cache(user_doc, target_roles):
	"""Replaces managed ConnectFest/existing roles cleanly while syncing Redis cache."""
	ensure_connectfest_roles(target_roles)
	preserved = ["Administrator"] if ("Administrator" in [r.role for r in (user_doc.roles or [])] and "Administrator" not in target_roles) else []
	final_roles = []
	for r_name in preserved + list(target_roles):
		if r_name not in final_roles:
			final_roles.append(r_name)
	user_doc.set("roles", [{"role": r_name} for r_name in final_roles])
	user_doc.user_type = "System User" if any(r in ("System Manager", "Administrator") for r in final_roles) else "Website User"
	_sync_user_scanner_cache(user_doc.name, final_roles)
	return final_roles


def admin_create_user(
	email=None,
	password=None,
	mobile_no=None,
	full_name=None,
	roles=None,
	**kwargs,
):
	"""
	Admin API: Create a Staff, Module Admin (Gallery / Stall+Pricing / Sponsor / CNR / Terms),
	or Gate Pass Scanner (Exhibitor / Visitor / Event) user with mandatory email + password
	and optional mobile_no (stored as NULL when omitted to respect UNIQUE constraints).
	"""
	try:
		err = check_admin_permission("user management")
		if err:
			return err

		data = extract_request_data(kwargs)
		clean_email = str(email or data.get("email") or data.get("user_email") or data.get("usr") or "").strip().lower()
		pwd = password if password is not None else (data.get("password") or data.get("pwd") or data.get("new_password"))
		pwd = str(pwd).strip() if pwd is not None else ""
		raw_mob = mobile_no if mobile_no is not None else (data.get("mobile_no") or data.get("phone") or data.get("mobile"))
		clean_mob = str(raw_mob).strip() if raw_mob is not None else ""

		if not clean_email or "@" not in clean_email or "." not in clean_email.split("@")[-1]:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "A valid email address is mandatory."}

		existing_name = None
		if frappe.db.exists("User", clean_email):
			existing_name = clean_email
		else:
			by_email = frappe.db.get_value("User", {"email": clean_email}, "name")
			if by_email:
				existing_name = by_email

		if existing_name in ("Administrator", "Guest"):
			frappe.local.response["http_status_code"] = 403
			return {"status": "forbidden", "message": "System accounts cannot be modified via this API."}

		if not existing_name and (not pwd or len(pwd) < 4):
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "A password (minimum 4 characters) is required."}
		if existing_name and pwd and len(pwd) < 4:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "Password must be at least 4 characters."}

		if clean_mob:
			dup_mob_user = frappe.db.get_value("User", {"mobile_no": clean_mob}, "name")
			if dup_mob_user and dup_mob_user != existing_name:
				frappe.local.response["http_status_code"] = 409
				return {
					"status": "error",
					"message": "This mobile number is already linked to another user.",
				}

		raw_roles_input = roles if roles is not None else data.get("roles")
		resolved_roles, unknown_roles = normalize_connectfest_roles(raw_roles_input, data=data, **kwargs)
		if unknown_roles:
			frappe.local.response["http_status_code"] = 400
			return {
				"status": "error",
				"message": f"Unrecognized role(s): {', '.join(unknown_roles)}",
				"valid_role_keys": list(CONNECTFEST_MODULE_ROLES.keys()) + ["exhibitor_scanner", "visitor_scanner", "event_scanner", "gate_scanner"],
			}
		if not resolved_roles:
			frappe.local.response["http_status_code"] = 400
			return {
				"status": "error",
				"message": "Please select at least one role or access scope (e.g., gallery, stall, sponsor, cnr, terms, exhibitor_scanner, visitor_scanner, event_scanner).",
				"valid_role_keys": list(CONNECTFEST_MODULE_ROLES.keys()) + ["exhibitor_scanner", "visitor_scanner", "event_scanner", "gate_scanner"],
			}

		ensure_connectfest_roles(resolved_roles)

		raw_fn = (
			full_name
			or data.get("full_name")
			or " ".join(p for p in [str(data.get("first_name") or "").strip(), str(data.get("last_name") or "").strip()] if p)
		)
		clean_fn = str(raw_fn or "").strip()

		if existing_name:
			user_doc = frappe.get_doc("User", existing_name)
			if clean_fn and "@" not in clean_fn:
				fn_parts = clean_fn.split(" ", 1)
				user_doc.first_name = fn_parts[0]
				user_doc.last_name = fn_parts[1] if len(fn_parts) > 1 else ""
				user_doc.full_name = clean_fn
			if clean_mob:
				user_doc.mobile_no = clean_mob
				user_doc.phone = clean_mob
			if "enabled" in data:
				user_doc.enabled = 1 if _truthy_flag(data.get("enabled")) else 0

			# Preserve non-managed roles (e.g. Website User, Exhibitor) so existing OTP/registration flows are untouched
			non_managed = [
				r.role for r in (user_doc.roles or [])
				if r.role not in CONNECTFEST_ALL_MANAGED_ROLES and r.role not in ("All", "Guest")
			]
			final_roles = []
			for r_name in non_managed + list(resolved_roles):
				if r_name not in final_roles:
					final_roles.append(r_name)

			user_doc.set("roles", [{"role": r_name} for r_name in final_roles])
			user_doc.user_type = "System User" if any(r in ("System Manager", "Administrator") for r in final_roles) else "Website User"
			user_doc.flags.ignore_permissions = True
			user_doc.flags.ignore_password_policy = True
			user_doc.save(ignore_permissions=True)

			if pwd:
				from frappe.utils.password import update_password
				update_password(user_doc.name, pwd)

			_sync_user_scanner_cache(user_doc.name, final_roles)
			frappe.clear_cache(user=user_doc.name)
			frappe.db.commit()

			perm_summary = get_user_permissions_summary(user_doc.name)
			frappe.local.response["http_status_code"] = 200
			return {
				"status": "success",
				"updated": True,
				"message": f"User '{clean_email}' updated with new access.",
				"user": _format_staff_user_response(user_doc, perm_summary),
				**perm_summary,
			}

		if not clean_fn or "@" in clean_fn:
			clean_fn = clean_email.split("@")[0].replace(".", " ").replace("_", " ").title()
		fn_parts = clean_fn.split(" ", 1)
		first_name = fn_parts[0]
		last_name = fn_parts[1] if len(fn_parts) > 1 else ""

		raw_enabled = data.get("enabled") if "enabled" in data else 1
		is_enabled = 1 if _truthy_flag(raw_enabled) else 0

		mob_val = clean_mob if clean_mob else None
		user_type = "System User" if any(r in ("System Manager", "Administrator") for r in resolved_roles) else "Website User"

		user_doc = frappe.get_doc({
			"doctype": "User",
			"email": clean_email,
			"username": clean_email,
			"first_name": first_name,
			"last_name": last_name,
			"full_name": clean_fn,
			"mobile_no": mob_val,
			"phone": mob_val,
			"enabled": is_enabled,
			"user_type": user_type,
			"send_welcome_email": 0,
			"roles": [{"role": r} for r in resolved_roles],
		})
		user_doc.flags.ignore_permissions = True
		user_doc.flags.ignore_password_policy = True
		user_doc.insert(ignore_permissions=True)

		from frappe.utils.password import update_password
		update_password(user_doc.name, pwd)

		_sync_user_scanner_cache(user_doc.name, resolved_roles)
		frappe.clear_cache(user=user_doc.name)
		frappe.db.commit()

		perm_summary = get_user_permissions_summary(user_doc.name)
		frappe.local.response["http_status_code"] = 201
		return {
			"status": "success",
			"message": f"User '{clean_email}' created successfully.",
			"user": _format_staff_user_response(user_doc, perm_summary),
			**perm_summary,
		}
	except Exception as e:
		return log_and_return_error("ConnectFest Admin Create User Error", e)


def create_user(**kwargs):
	"""Alias for admin_create_user."""
	return admin_create_user(**kwargs)


def admin_create_staff_user(**kwargs):
	"""Alias for admin_create_user."""
	return admin_create_user(**kwargs)


def admin_update_user(
	email=None,
	user_email=None,
	password=None,
	mobile_no=None,
	full_name=None,
	roles=None,
	enabled=None,
	**kwargs,
):
	"""
	Admin API: Update an existing user's roles/access, optional mobile_no,
	full_name, enabled state, or password.
	"""
	try:
		err = check_admin_permission("user management")
		if err:
			return err

		data = extract_request_data(kwargs)
		raw_target = str(email or user_email or data.get("email") or data.get("user_email") or data.get("user") or "").strip().lower()
		if not raw_target:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "User email is required."}

		target_name = _resolve_user_doc_name(raw_target)
		if not target_name or not frappe.db.exists("User", target_name):
			frappe.local.response["http_status_code"] = 404
			return {"status": "error", "message": "User not found."}
		if target_name in ("Administrator", "Guest"):
			frappe.local.response["http_status_code"] = 403
			return {"status": "forbidden", "message": "System core accounts cannot be modified via this API."}

		user_doc = frappe.get_doc("User", target_name)

		has_role_payload = (
			roles is not None
			or any(k in data or k in kwargs for k in (
				"roles", "role", "access", "permissions", "modules",
				"scan_type", "scanner_type", "scanner_scope",
				"gallery", "gallery_access", "stall", "stall_access",
				"tier_pricing", "tier_pricing_access", "pricing",
				"sponsor", "sponser", "sponsor_access", "sponser_access",
				"bni", "bni_member", "bni_members", "bni_access", "bni_member_access",
				"cnr", "crn", "cnr_member", "crn_member", "cnr_access", "crn_access",
				"terms", "terms_and_conditions", "terms_access",
				"referral", "referral_code", "referal", "referal_code", "referral_access", "referal_access", "referral_code_generate", "referal_code_generate",
				"stall_leads", "stall_lead", "leads", "leads_access", "stall_leads_access",
				"exhibitor_scanner", "visitor_scanner", "event_scanner", "gate_scanner",
			))
		)

		if has_role_payload:
			raw_roles_input = roles if roles is not None else data.get("roles")
			resolved_roles, unknown_roles = normalize_connectfest_roles(raw_roles_input, data=data, **kwargs)
			if unknown_roles:
				frappe.local.response["http_status_code"] = 400
				return {
					"status": "error",
					"message": f"Unrecognized role(s): {', '.join(unknown_roles)}",
				}
			if not resolved_roles:
				frappe.local.response["http_status_code"] = 400
				return {
					"status": "error",
					"message": "At least one valid role/access must remain assigned when updating roles.",
				}
			_apply_user_roles_and_cache(user_doc, resolved_roles)
			# Expire all active tokens/sessions for this user when their roles change
			revoke_auth_token(user=target_name)

		if mobile_no is not None or any(k in data or k in kwargs for k in ("mobile_no", "phone", "mobile")):
			raw_mob = mobile_no if mobile_no is not None else (data.get("mobile_no") if "mobile_no" in data else (data.get("phone") if "phone" in data else data.get("mobile")))
			clean_mob = str(raw_mob).strip() if raw_mob is not None else ""
			if clean_mob:
				dup = frappe.db.get_value("User", {"mobile_no": clean_mob, "name": ["!=", target_name]}, "name")
				if dup:
					frappe.local.response["http_status_code"] = 409
					return {
						"status": "error",
						"message": "This mobile number is already linked to another user.",
					}
				user_doc.mobile_no = clean_mob
				user_doc.phone = clean_mob
			else:
				user_doc.mobile_no = None
				user_doc.phone = None

		if full_name or data.get("full_name"):
			clean_fn = str(full_name or data.get("full_name")).strip()
			fn_parts = clean_fn.split(" ", 1)
			user_doc.first_name = fn_parts[0]
			user_doc.last_name = fn_parts[1] if len(fn_parts) > 1 else ""
			user_doc.full_name = clean_fn

		raw_en = enabled if enabled is not None else (data.get("enabled") if "enabled" in data else None)
		if raw_en is not None:
			new_en_val = 1 if _truthy_flag(raw_en) else 0
			if new_en_val == 0:
				sess_user, _ = resolve_authenticated_session_user(**kwargs)
				resolved_sess = _resolve_user_doc_name(sess_user) or sess_user or ""
				if resolved_sess and target_name.lower() == resolved_sess.lower():
					frappe.local.response["http_status_code"] = 400
					return {"status": "error", "message": "You cannot disable your own account."}
				revoke_auth_token(user=target_name)
			user_doc.enabled = new_en_val

		user_doc.flags.ignore_permissions = True
		user_doc.flags.ignore_password_policy = True
		user_doc.save(ignore_permissions=True)

		pwd = password if password is not None else (data.get("password") or data.get("pwd") or data.get("new_password"))
		if pwd is not None and str(pwd).strip():
			clean_pwd = str(pwd).strip()
			if len(clean_pwd) < 4:
				frappe.local.response["http_status_code"] = 400
				return {"status": "error", "message": "Password must be at least 4 characters."}
			from frappe.utils.password import update_password
			update_password(target_name, clean_pwd)

		frappe.clear_cache(user=target_name)
		frappe.db.commit()

		perm_summary = get_user_permissions_summary(target_name)
		return {
			"status": "success",
			"message": f"User '{target_name}' updated successfully.",
			"user": _format_staff_user_response(user_doc, perm_summary),
			**perm_summary,
		}
	except Exception as e:
		return log_and_return_error("ConnectFest Admin Update User Error", e)


def update_user(**kwargs):
	"""Alias for admin_update_user."""
	return admin_update_user(**kwargs)


def admin_update_user_roles(**kwargs):
	"""Alias for admin_update_user focused on role updates."""
	return admin_update_user(**kwargs)


def admin_assign_user_roles(**kwargs):
	"""Alias for admin_update_user focused on role assignment."""
	return admin_update_user(**kwargs)


def admin_get_roles(**kwargs):
	"""
	Admin API: Lists all selectable ConnectFest RBAC roles and module CRUD permissions
	for user creation and role assignment forms.
	"""
	err = check_admin_permission("user management")
	if err:
		return err

	ensure_connectfest_roles()
	return {
		"status": "success",
		"scanner_roles": [
			{
				"key": "exhibitor_scanner",
				"role": "ConnectFest Exhibitor Scanner",
				"label": "Exhibitor Pass Scanner",
				"description": "Can scan and view ONLY Exhibitor passes.",
			},
			{
				"key": "visitor_scanner",
				"role": "ConnectFest Visitor Scanner",
				"label": "Visitor Pass Scanner",
				"description": "Can scan and view ONLY Visitor passes.",
			},
			{
				"key": "event_scanner",
				"role": "ConnectFest Event Scanner",
				"label": "BNI Event Pass Scanner",
				"description": "Can scan and view ONLY BNI Event passes.",
			},
		],
		"module_roles": [
			{
				"key": "gallery",
				"role": "ConnectFest Gallery Admin",
				"label": "Gallery Admin (CRUD)",
				"description": "Gallery CRUD operations only.",
			},
			{
				"key": "stall",
				"role": "ConnectFest Stall Admin",
				"label": "Stall & Tier Pricing Admin (CRUD)",
				"description": "Stall CRUD and Tier Pricing CRUD operations only.",
				"includes": ["stall", "tier_pricing"],
			},
			{
				"key": "sponsor",
				"role": "ConnectFest Sponsor Admin",
				"label": "Sponsor Admin (CRUD)",
				"description": "Sponsor CRUD operations only.",
			},
			{
				"key": "bni_members",
				"role": "ConnectFest BNI Member Admin",
				"label": "BNI Member Admin (CRUD)",
				"description": "BNI Member CRUD operations only.",
			},
			{
				"key": "terms",
				"role": "ConnectFest Terms Admin",
				"label": "Terms & Conditions Admin (CRUD)",
				"description": "Terms & Conditions CRUD operations only.",
			},
			{
				"key": "dashboard",
				"role": "ConnectFest Dashboard Admin",
				"label": "Dashboard Admin",
				"description": "Access to admin dashboard data and stall metrics.",
			},
			{
				"key": "user_directory",
				"role": "ConnectFest User Directory Admin",
				"label": "User Directory Admin",
				"description": "View, enable/disable users and access user directory.",
			},
			{
				"key": "referral",
				"role": "ConnectFest Referral Admin",
				"label": "Referral Code Admin",
				"description": "Can generate and view referral codes for free stall booking.",
			},
			{
				"key": "stall_leads",
				"role": "ConnectFest Stall Leads Viewer",
				"label": "Stall Leads Viewer (GET)",
				"description": "Read-only GET access to view all exhibitor-captured stall leads and remarks.",
			},
		],
	}


def get_available_roles(**kwargs):
	"""Alias for admin_get_roles."""
	return admin_get_roles(**kwargs)


def admin_change_user_password(email=None, user_email=None, new_password=None, password=None, **kwargs):
	"""Admin API: Change another user's password. Requires admin token."""
	try:
		err = check_admin_permission("user management")
		if err:
			return err
		data = extract_request_data(kwargs)
		target = str(email or user_email or data.get("email") or data.get("user_email") or "").strip().lower()
		new_pwd = str(new_password or password or data.get("new_password") or data.get("password") or "").strip()
		if not target:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "User email is required."}
		if not new_pwd or len(new_pwd) < 4:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "New password must be at least 4 characters."}
		resolved = _resolve_user_doc_name(target)
		if not resolved or not frappe.db.exists("User", resolved):
			frappe.local.response["http_status_code"] = 404
			return {"status": "error", "message": "User not found."}
		if resolved in ("Administrator", "Guest"):
			frappe.local.response["http_status_code"] = 403
			return {"status": "forbidden", "message": "System accounts cannot be modified via this API."}
		from frappe.utils.password import update_password
		update_password(resolved, new_pwd)
		revoke_auth_token(user=resolved)
		frappe.db.commit()
		return {
			"status": "success",
			"message": f"Password for '{resolved}' updated successfully. All existing sessions have been revoked.",
			"user": resolved,
		}
	except Exception as e:
		return log_and_return_error("ConnectFest Admin Change Password Error", e)


def change_user_password(**kwargs):
	"""Alias for admin_change_user_password."""
	return admin_change_user_password(**kwargs)


def admin_get_user_access(email=None, **kwargs):
	"""
	Admin API: Returns the full RBAC permission summary for a specific user.
	Reads roles from Frappe tabHas Role (Frappe-native storage).
	If email is omitted, returns all staff users and their access.
	"""
	try:
		err = check_admin_permission("user directory access")
		if err:
			return err
		data = extract_request_data(kwargs)
		target = str(email or data.get("email") or data.get("user_email") or "").strip().lower()

		if target:
			resolved = _resolve_user_doc_name(target)
			if not resolved or not frappe.db.exists("User", resolved):
				frappe.local.response["http_status_code"] = 404
				return {"status": "error", "message": "User not found."}
			perm = get_user_permissions_summary(resolved)
			u_doc = frappe.db.get_value("User", resolved, ["full_name", "mobile_no", "enabled", "email"], as_dict=True) or {}
			raw_has_roles = frappe.db.sql("""
				SELECT role FROM `tabHas Role`
				WHERE parent = %s AND parenttype = 'User'
				ORDER BY role
			""", (resolved,), as_dict=True)
			frappe_roles = [r.role for r in raw_has_roles]
			return {
				"status": "success",
				"user": resolved,
				"email": u_doc.get("email") or resolved,
				"full_name": u_doc.get("full_name") or "",
				"mobile_no": u_doc.get("mobile_no") or "",
				"enabled": cint(u_doc.get("enabled", 1)),
				"frappe_roles": frappe_roles,
				"roles": perm["roles"],
				"access": perm["access"],
			}
		else:
			import math
			page = max(1, cint(data.get("page") or kwargs.get("page") or 1))
			raw_limit = data.get("limit") or data.get("page_size") or kwargs.get("limit") or kwargs.get("page_size")
			limit = min(200, max(1, cint(raw_limit or 20)))
			offset = (page - 1) * limit

			staff_roles = tuple(
				list(CONNECTFEST_MODULE_ROLES.values())
				+ list(CONNECTFEST_SCANNER_ROLES.values())
				+ list(CONNECTFEST_LEGACY_SCANNER_ROLES)
			)
			all_staff = frappe.db.sql("""
				SELECT DISTINCT u.name, u.email, u.full_name, u.mobile_no, u.enabled
				FROM `tabUser` u
				JOIN `tabHas Role` r ON r.parent = u.name
				WHERE r.parenttype = 'User' AND r.role IN %(roles)s
				ORDER BY u.full_name
			""", {"roles": staff_roles}, as_dict=True)

			total = len(all_staff)
			paged_staff = all_staff[offset:offset + limit]
			total_pages = math.ceil(total / limit) if limit > 0 else 1

			# Bulk fetch all roles for paged staff in 1 SQL query (eliminates N+1)
			roles_map = {}
			if paged_staff:
				staff_names = tuple(u.name for u in paged_staff)
				role_rows = frappe.db.sql("""
					SELECT parent, role FROM `tabHas Role`
					WHERE parenttype = 'User' AND parent IN %(parents)s
				""", {"parents": staff_names}, as_dict=True)
				for rr in role_rows:
					roles_map.setdefault(rr.parent, []).append(rr.role)

			result = []
			for u in paged_staff:
				u_roles = roles_map.get(u.name, [])
				perm = _summarize_roles_fast(
					u_roles,
					super_admin_override=(u.name == "Administrator" or any(r in CONNECTFEST_SUPER_ADMIN_ROLES for r in u_roles)),
				)
				result.append({
					"name": u.name,
					"email": u.email or u.name,
					"full_name": u.full_name or "",
					"mobile_no": u.mobile_no or "",
					"enabled": cint(u.enabled),
					"roles": perm["roles"],
					"access": perm["access"],
				})
			return {
				"status": "success",
				"total": total,
				"page": page,
				"limit": limit,
				"total_pages": total_pages,
				"has_next": (page * limit) < total,
				"has_prev": page > 1,
				"users": result,
			}
	except Exception as e:
		return log_and_return_error("ConnectFest Admin Get User Access Error", e)


def get_user_access(**kwargs):
	"""Alias for admin_get_user_access."""
	return admin_get_user_access(**kwargs)


def who_has_access(**kwargs):
	"""Alias for admin_get_user_access."""
	return admin_get_user_access(**kwargs)


def admin_toggle_user_status(user_email=None, mobile_no=None, enabled=None, **kwargs):
	"""
	Admin API to enable or disable attendee User accounts.
	Requires System Manager or Administrator privileges.
	"""
	try:
		from frappe.utils import cint
		from connectfest.services.common import parse_boolean
		err = check_admin_permission("user status controls")
		if err:
			return err

		data = extract_request_data(kwargs)
		is_delete = parse_boolean(data.get("delete", 0)) or parse_boolean(data.get("is_delete", 0))
		if is_delete and (
			data.get("emails")
			or data.get("user_emails")
			or data.get("users")
			or data.get("mobile_numbers")
			or kwargs.get("emails")
			or kwargs.get("users")
			or kwargs.get("mobile_numbers")
		):
			return admin_delete_user(**kwargs)

		target_email = (user_email or data.get("user_email") or data.get("email") or "").strip().lower()
		target_mob = (mobile_no or data.get("mobile_no") or data.get("phone") or "").strip()

		raw_enabled = enabled if enabled is not None else data.get("enabled")
		if raw_enabled is None:
			new_enabled = 1
		elif isinstance(raw_enabled, bool):
			new_enabled = 1 if raw_enabled else 0
		else:
			s = str(raw_enabled).strip().lower()
			new_enabled = 0 if s in ("0", "false", "no", "disabled", "disable") else 1

		if not target_email and target_mob:
			target_email = frappe.db.get_value("ConnectFest Registration", {"mobile_no": target_mob}, "email") or frappe.db.get_value("ConnectFest Visitor Registration", {"mobile_no": target_mob}, "email") or frappe.db.get_value("User", {"phone": target_mob}, "name")

		if not target_email:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "Target user_email or mobile_no is required"}

		target_name = _resolve_user_doc_name(target_email) or target_email
		if not frappe.db.exists("User", target_name):
			frappe.local.response["http_status_code"] = 404
			return {"status": "error", "message": "User not found. Please check your entered email address."}

		if is_delete or new_enabled == 0:
			if target_name in ("Administrator", "Guest"):
				frappe.local.response["http_status_code"] = 403
				return {"status": "forbidden", "message": "System core accounts cannot be disabled or deleted."}
			sess_user, _ = resolve_authenticated_session_user(**kwargs)
			resolved_sess = _resolve_user_doc_name(sess_user) or sess_user or ""
			if resolved_sess and target_name.lower() == resolved_sess.lower():
				frappe.local.response["http_status_code"] = 400
				return {"status": "error", "message": "You cannot disable or delete your own account."}

		if is_delete:
			revoke_auth_token(user=target_name)
			deleted_counts = {"registrations": 0, "visitor_registrations": 0, "bni_event_registrations": 0, "stalls_released": 0}

			# Release any stalls booked/held/blocked by this user
			stall_conds = ["booked_by_email = %(em)s"]
			stall_params = {"em": target_email}
			if target_mob:
				stall_conds.append("booked_by_mobile = %(mob)s")
				stall_params["mob"] = target_mob
			held_stalls = frappe.db.sql(
				f"SELECT name FROM `tabConnectFest Stall` WHERE {' OR '.join(stall_conds)}",
				stall_params,
				as_dict=True,
			)
			for st in held_stalls:
				frappe.db.set_value(
					"ConnectFest Stall",
					st.name,
					{
						"status": "Available",
						"is_blocked_by_admin": 0,
						"blocked_reason": None,
						"booked_by_registration": None,
						"booked_by_name": None,
						"booked_by_company": None,
						"booked_by_email": None,
						"booked_by_mobile": None,
						"payment_mode": None,
						"hold_token": None,
						"hold_expires_at": None,
					},
					update_modified=True,
				)
				deleted_counts["stalls_released"] += 1

			# Delete related ConnectFest records
			for dt, key in (
				("ConnectFest Registration", "registrations"),
				("ConnectFest Visitor Registration", "visitor_registrations"),
				("ConnectFest BNI Event Registration", "bni_event_registrations"),
			):
				if frappe.db.table_exists(dt):
					cond_list = ["LOWER(TRIM(email)) = %(em)s"]
					if target_mob:
						cond_list.append("mobile_no = %(mob)s")
					rows = frappe.db.sql(
						f"SELECT name FROM `tab{dt}` WHERE {' OR '.join(cond_list)}",
						stall_params,
						as_dict=True,
					)
					for r in rows:
						frappe.delete_doc(dt, r.name, ignore_permissions=True, force=True)
						deleted_counts[key] += 1

			if frappe.db.table_exists("ConnectFest Auth Token"):
				for tok_name in frappe.get_all("ConnectFest Auth Token", filters={"user": target_name}, pluck="name"):
					frappe.delete_doc("ConnectFest Auth Token", tok_name, ignore_permissions=True, force=True)

			frappe.delete_doc("User", target_name, ignore_permissions=True, force=True)
			frappe.db.commit()

			if deleted_counts["stalls_released"] > 0:
				try:
					from connectfest.services.stalls import invalidate_stalls_cache
					invalidate_stalls_cache()
				except Exception:
					pass

			return {
				"status": "success",
				"action": "deleted",
				"message": f"User {target_name} has been deleted successfully.",
				"user": target_name,
				"deleted": True,
				"deleted_records": deleted_counts,
			}

		frappe.db.set_value("User", target_name, "enabled", new_enabled)
		if new_enabled == 0:
			revoke_auth_token(user=target_name)

		# Also update registration doc if exists
		new_status = "Registered" if new_enabled else "Cancelled"
		if frappe.db.exists("ConnectFest Registration", {"email": target_email}):
			frappe.db.set_value("ConnectFest Registration", {"email": target_email}, "status", new_status)
		if frappe.db.exists("ConnectFest Visitor Registration", {"email": target_email}):
			frappe.db.set_value("ConnectFest Visitor Registration", {"email": target_email}, "status", new_status)

		frappe.db.commit()

		action_text = "enabled" if new_enabled else "disabled"
		return {
			"status": "success",
			"message": f"User {target_name} has been {action_text} successfully.",
			"user": target_name,
			"enabled": new_enabled,
			"account_status": action_text.capitalize()
		}
	except Exception as e:
		return log_and_return_error("ConnectFest Toggle User Error", e)


def admin_grant_referral_access(email=None, user_email=None, mobile_no=None, full_name=None, enable=None, **kwargs):
	"""
	Super Admin API to grant or revoke referral code generation privilege ('ConnectFest Referral Admin')
	to an existing attendee or user by email or mobile_no.
	"""
	try:
		err = check_admin_permission("referral access delegation", **kwargs)
		if err:
			return err

		data = extract_request_data(kwargs)
		target_email = (
			(email if isinstance(email, str) else None)
			or (user_email if isinstance(user_email, str) else None)
			or data.get("email")
			or data.get("user_email")
			or data.get("user")
			or ""
		).strip().lower()
		target_mob = (
			(mobile_no if isinstance(mobile_no, str) else None)
			or data.get("mobile_no")
			or data.get("phone")
			or data.get("mobile")
			or ""
		).strip()

		raw_en = enable if enable is not None else (
			data.get("enable") if "enable" in data else (
				data.get("enabled") if "enabled" in data else data.get("referral_code_generate")
			)
		)
		if raw_en is None:
			new_en = 1
		else:
			new_en = 1 if _truthy_flag(raw_en) else 0

		if not target_email and target_mob:
			target_email = (
				frappe.db.get_value("ConnectFest Registration", {"mobile_no": target_mob}, "email")
				or frappe.db.get_value("ConnectFest Visitor Registration", {"mobile_no": target_mob}, "email")
				or frappe.db.get_value("ConnectFest BNI Event Registration", {"mobile_no": target_mob}, "email")
				or frappe.db.get_value("ConnectFest CNR Member", {"mobile_no": target_mob}, "email")
				or frappe.db.get_value("User", {"mobile_no": target_mob}, "name")
				or frappe.db.get_value("User", {"phone": target_mob}, "name")
				or ""
			).strip().lower()

		if not target_email:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "Valid email or registered mobile_no is required."}

		target_name = _resolve_user_doc_name(target_email) or target_email
		if target_name in ("Administrator", "Guest"):
			frappe.local.response["http_status_code"] = 403
			return {"status": "forbidden", "message": "System core accounts cannot be modified via this API."}

		if not frappe.db.exists("User", target_name):
			# Check if attendee exists in ConnectFest tables before creating User
			reg_fn = (
				(full_name if isinstance(full_name, str) else None)
				or data.get("full_name")
				or frappe.db.get_value("ConnectFest Registration", {"email": target_email}, "full_name")
				or frappe.db.get_value("ConnectFest Visitor Registration", {"email": target_email}, "full_name")
				or frappe.db.get_value("ConnectFest BNI Event Registration", {"email": target_email}, "full_name")
				or frappe.db.get_value("ConnectFest CNR Member", {"email": target_email}, "member_name")
			)
			if not reg_fn:
				frappe.local.response["http_status_code"] = 404
				return {"status": "error", "message": f"User '{target_email}' not found."}
			ensure_frappe_user(target_email, reg_fn, target_mob, role="Website User")
			target_name = _resolve_user_doc_name(target_email) or target_email

		ensure_connectfest_roles(["ConnectFest Referral Admin"])
		user_doc = frappe.get_doc("User", target_name)
		current_roles = [r.role for r in (user_doc.roles or []) if r.role not in ("All", "Guest")]

		if new_en:
			if "ConnectFest Referral Admin" not in current_roles:
				current_roles.append("ConnectFest Referral Admin")
		else:
			current_roles = [r for r in current_roles if r != "ConnectFest Referral Admin"]
			if not current_roles:
				current_roles = ["Website User"]

		_apply_user_roles_and_cache(user_doc, current_roles)
		user_doc.flags.ignore_permissions = True
		user_doc.save(ignore_permissions=True)
		frappe.clear_cache(user=target_name)
		frappe.db.commit()

		perm_summary = get_user_permissions_summary(target_name)
		return {
			"status": "success",
			"message": f"Referral code generation access {'granted to' if new_en else 'revoked from'} {target_name}.",
			"user": target_name,
			"referral_code_generate": bool(new_en or is_admin_user(target_name)),
			**perm_summary,
		}
	except Exception as e:
		return log_and_return_error("ConnectFest Grant Referral Access Error", e)


def admin_grant_scanner_access(email=None, user_email=None, mobile_no=None, full_name=None, enable=None, **kwargs):
	"""
	Admin API to delegate gate pass scanning access to a specific user (staff, volunteer, guard).
	Allows them to scan and verify both Visitor passes and BNI Event passes at venue gates.
	Accepts ONLY email: {"email": "user@example.com", "enable": 0/1}
	"""
	err = check_admin_permission("scanner access delegation")
	if err:
		return err

	if isinstance(email, dict):
		kwargs.update(email)
		email = None
	if isinstance(user_email, dict):
		kwargs.update(user_email)
		user_email = None

	data = extract_request_data(kwargs)
	target_email = (
		(email if isinstance(email, str) else None)
		or (user_email if isinstance(user_email, str) else None)
		or data.get("email")
		or data.get("user_email")
		or data.get("user")
		or ""
	).strip().lower()
	target_mob = (
		(mobile_no if isinstance(mobile_no, str) else None)
		or data.get("mobile_no")
		or data.get("phone")
		or data.get("mobile")
		or ""
	).strip()
	name = (
		(full_name if isinstance(full_name, str) else None)
		or data.get("full_name")
		or data.get("name")
		or ""
	).strip()

	raw_enabled = None
	if "enable" in data:
		raw_enabled = data.get("enable")
	elif "enabled" in data:
		raw_enabled = data.get("enabled")
	elif "status" in data:
		raw_enabled = data.get("status")
	elif enable is not None:
		raw_enabled = enable

	if raw_enabled is None:
		new_enabled = 1
	elif isinstance(raw_enabled, bool):
		new_enabled = 1 if raw_enabled else 0
	elif isinstance(raw_enabled, (int, float)):
		new_enabled = 1 if int(raw_enabled) != 0 else 0
	else:
		s = str(raw_enabled).strip().lower()
		new_enabled = 0 if s in ("0", "false", "no", "disabled", "disable", "revoke", "") else 1

	if not target_email and target_mob:
		target_email = (
			frappe.db.get_value("ConnectFest Registration", {"mobile_no": target_mob}, "email")
			or frappe.db.get_value("ConnectFest Visitor Registration", {"mobile_no": target_mob}, "email")
			or frappe.db.get_value("ConnectFest BNI Event Registration", {"mobile_no": target_mob}, "email")
			or frappe.db.get_value("User", {"phone": target_mob}, "name")
			or frappe.db.get_value("User", {"mobile_no": target_mob}, "name")
		)

	if not target_email:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "Email ('email') is required to grant scanner access"}

	target_email = target_email.strip().lower()

	# Fast O(1) Check User Existence via direct indexed SQL (sub-millisecond)
	# Gate Scanner is a staff/security privilege. Do NOT auto-create dummy users for non-existent emails!
	u_rows = frappe.db.sql(
		"SELECT name, full_name, mobile_no, phone FROM `tabUser` WHERE name = %s LIMIT 1",
		(target_email,),
		as_dict=True
	)
	reg_user = None
	if not u_rows:
		reg_rows = frappe.db.sql("""
			SELECT full_name, mobile_no FROM `tabConnectFest Registration` WHERE email = %(email)s
			UNION
			SELECT full_name, mobile_no FROM `tabConnectFest Visitor Registration` WHERE email = %(email)s
			UNION
			SELECT full_name, mobile_no FROM `tabConnectFest BNI Event Registration` WHERE email = %(email)s
			LIMIT 1
		""", {"email": target_email}, as_dict=True)
		if reg_rows:
			reg_user = reg_rows[0]
		elif target_mob:
			mob_rows = frappe.db.sql("""
				SELECT full_name, email, mobile_no FROM `tabConnectFest Registration` WHERE mobile_no = %(mob)s
				UNION
				SELECT full_name, email, mobile_no FROM `tabConnectFest Visitor Registration` WHERE mobile_no = %(mob)s
				UNION
				SELECT full_name, email, mobile_no FROM `tabConnectFest BNI Event Registration` WHERE mobile_no = %(mob)s
				LIMIT 1
			""", {"mob": target_mob}, as_dict=True)
			if mob_rows and mob_rows[0].get("email"):
				target_email = mob_rows[0]["email"].strip().lower()
				reg_user = mob_rows[0]

		if not reg_user:
			frappe.local.response["http_status_code"] = 404
			return {
				"status": "error",
				"message": "User not found. Please check the email address or register first."
			}

		# Registered in ConnectFest but User record not yet created: provision once
		ensure_frappe_user(
			target_email,
			full_name=reg_user.get("full_name") or name,
			mobile_no=reg_user.get("mobile_no") or target_mob,
			role="Website User"
		)
		u_rows = frappe.db.sql(
			"SELECT name, full_name, mobile_no, phone FROM `tabUser` WHERE name = %s LIMIT 1",
			(target_email,),
			as_dict=True
		)

	u_data = u_rows[0] if u_rows else {}
	if not name:
		name = u_data.get("full_name") or (reg_user.get("full_name") if reg_user else None) or target_email.split("@")[0].title()

	# Fast O(1) Role check from tabHas Role
	has_role = bool(frappe.db.sql(
		"SELECT name FROM `tabHas Role` WHERE parent = %s AND role = 'ConnectFest Gate Scanner' LIMIT 1",
		(target_email,)
	))
	cache = frappe.cache()

	if new_enabled:
		if not has_role:
			# Ensure role exists in tabRole
			if not frappe.db.exists("Role", "ConnectFest Gate Scanner"):
				try:
					r_doc = frappe.get_doc({
						"doctype": "Role",
						"role_name": "ConnectFest Gate Scanner",
						"desk_access": 0,
					})
					r_doc.insert(ignore_permissions=True)
				except Exception:
					pass
			# Direct insert into tabHas Role (ultra-fast <5ms, completely bypasses heavy User.save and link validations)
			doc = frappe.get_doc({
				"doctype": "Has Role",
				"parent": target_email,
				"parenttype": "User",
				"parentfield": "roles",
				"role": "ConnectFest Gate Scanner",
			})
			doc.db_insert()
			frappe.clear_cache(user=target_email)
			cache.hdel("roles", target_email)
			revoke_auth_token(user=target_email)
		try:
			cache.sadd("connectfest:scanner_users", target_email)
			if target_mob or u_data.get("mobile_no"):
				cache.sadd("connectfest:scanner_users", target_mob or u_data.get("mobile_no"))
		except Exception:
			pass
		msg = f"Gate Scanner access granted successfully to '{target_email}' ({name}). They can now scan visitor and event passes."
	else:
		if has_role:
			# Direct delete from tabHas Role (instant, no User.save, no LinkValidationError)
			frappe.db.sql("DELETE FROM `tabHas Role` WHERE parent = %s AND role = 'ConnectFest Gate Scanner'", (target_email,))
			frappe.clear_cache(user=target_email)
			cache.hdel("roles", target_email)
			revoke_auth_token(user=target_email)
		try:
			cache.srem("connectfest:scanner_users", target_email)
			if target_mob or u_data.get("mobile_no"):
				cache.srem("connectfest:scanner_users", target_mob or u_data.get("mobile_no"))
		except Exception:
			pass
		msg = f"Gate Scanner access revoked for '{target_email}'."

	frappe.db.commit()
	user_mobile_val = target_mob or u_data.get("mobile_no") or u_data.get("phone") or ""
	return {
		"status": "success",
		"message": msg,
		"user": target_email,
		"full_name": name,
		"mobile_no": user_mobile_val,
		"scanner_access": bool(new_enabled),
		"role": "ConnectFest Gate Scanner" if new_enabled else None,
	}


def admin_get_scanner_users(**kwargs):
	"""
	Admin API: Returns a list of all users who have Gate Scanner (all or scoped) privileges.
	Supports pagination via `page` and `limit` / `page_size`.
	"""
	err = check_admin_permission("scanner users directory")
	if err:
		return err

	import math
	data = extract_request_data(kwargs)
	page = max(1, cint(data.get("page") or kwargs.get("page") or 1))
	raw_limit = data.get("limit") or data.get("page_size") or kwargs.get("limit") or kwargs.get("page_size")
	limit = min(200, max(1, cint(raw_limit or 20)))
	offset = (page - 1) * limit

	scanner_role_names = list(CONNECTFEST_SCANNER_ROLES.values()) + list(CONNECTFEST_LEGACY_SCANNER_ROLES)
	all_scanner_users = frappe.db.sql("""
		SELECT DISTINCT u.name as email, u.full_name, u.mobile_no, u.phone, u.enabled, u.creation, u.last_login
		FROM `tabUser` u
		JOIN `tabHas Role` r ON r.parent = u.name
		WHERE r.role IN %(roles)s
		ORDER BY u.creation DESC
	""", {"roles": tuple(scanner_role_names)}, as_dict=True)

	total_scanners = len(all_scanner_users)
	total_pages = math.ceil(total_scanners / limit) if limit > 0 else 1
	scanner_users = all_scanner_users[offset:offset + limit]

	if scanner_users:
		scanner_emails = tuple(u.get("email") for u in scanner_users if u.get("email"))
		vis_map = dict(frappe.db.sql("""
			SELECT checked_in_by, COUNT(name) FROM `tabConnectFest Visitor Registration`
			WHERE checked_in_by IN %(m)s GROUP BY checked_in_by
		""", {"m": scanner_emails})) if scanner_emails else {}
		bni_map = dict(frappe.db.sql("""
			SELECT checked_in_by, COUNT(name) FROM `tabConnectFest BNI Event Registration`
			WHERE checked_in_by IN %(m)s GROUP BY checked_in_by
		""", {"m": scanner_emails})) if scanner_emails else {}
		ex1_map = dict(frappe.db.sql("""
			SELECT checked_in_by, COUNT(name) FROM `tabConnectFest Registration`
			WHERE checked_in_by IN %(m)s GROUP BY checked_in_by
		""", {"m": scanner_emails})) if scanner_emails else {}
		ex2_map = dict(frappe.db.sql("""
			SELECT pass_2_checked_in_by, COUNT(name) FROM `tabConnectFest Registration`
			WHERE pass_2_checked_in_by IN %(m)s GROUP BY pass_2_checked_in_by
		""", {"m": scanner_emails})) if scanner_emails else {}
		roles_map = {}
		if scanner_emails:
			for rr in frappe.db.sql("""
				SELECT parent, role FROM `tabHas Role`
				WHERE parenttype = 'User' AND parent IN %(m)s
			""", {"m": scanner_emails}, as_dict=True):
				roles_map.setdefault(rr.parent, []).append(rr.role)

		for u in scanner_users:
			mail = u.get("email")
			u_roles = roles_map.get(mail, [])
			perm_summary = _summarize_roles_fast(
				u_roles,
				super_admin_override=(mail == "Administrator" or any(r in CONNECTFEST_SUPER_ADMIN_ROLES for r in u_roles)),
			)
			u["passes_scanned"] = cint(vis_map.get(mail, 0)) + cint(bni_map.get(mail, 0)) + cint(ex1_map.get(mail, 0)) + cint(ex2_map.get(mail, 0))
			u["scanner_scopes"] = sorted([sc for sc, ok in perm_summary["scanner_access"].items() if ok])
			u["scanner_access"] = perm_summary["scanner_access"]
			u["roles"] = perm_summary["roles"]
			u["scanner_role"] = ", ".join([r for r in perm_summary["roles"] if "Scanner" in r]) or "ConnectFest Gate Scanner"

	return {
		"status": "success",
		"total_scanners": total_scanners,
		"total": total_scanners,
		"page": page,
		"limit": limit,
		"total_pages": total_pages,
		"has_next": (page * limit) < total_scanners,
		"has_prev": page > 1,
		"scanners": scanner_users,
	}


def admin_revoke_scanner_access(user_email=None, mobile_no=None, **kwargs):
	"""Alias to quickly revoke gate scanner access with just email."""
	if isinstance(user_email, dict):
		kwargs.update(user_email)
		user_email = None
	return admin_grant_scanner_access(user_email=user_email, mobile_no=mobile_no, enable=0, **kwargs)


def admin_toggle_scanner_access(user_email=None, mobile_no=None, enable=None, **kwargs):
	"""Alias to toggle gate scanner access. If enable is not given, inverts current status."""
	if isinstance(user_email, dict):
		kwargs.update(user_email)
		user_email = None

	if enable is None and "enable" not in kwargs and "enabled" not in kwargs and "status" not in kwargs:
		data = extract_request_data(kwargs)
		target = (user_email or data.get("email") or data.get("user_email") or "").strip().lower()
		if target and frappe.db.exists("User", target):
			current_roles = frappe.get_roles(target)
			enable = 0 if "ConnectFest Gate Scanner" in current_roles else 1

	return admin_grant_scanner_access(user_email=user_email, mobile_no=mobile_no, enable=enable, **kwargs)


@handle_api_errors("ConnectFest Admin Get All Users Error")
def admin_get_all_users(**kwargs):
	"""
	Admin API: Returns a unified directory of all users in ConnectFest.
	Includes:
	- Role categorization: Exhibitor, Visitor, Administrator, Website User
	- Exhibitor details (company, stall number, payment status, amount)
	- Visitor details (pass code, which day, checked-in status)
	- Filter by role ('exhibitor', 'visitor', 'admin', 'all')
	- Filter by status ('active' / enabled=1, 'disabled' / enabled=0)
	- Search by name, email, phone, stall number, pass code
	- Comprehensive summary counts & pagination
	Requires System Manager or Administrator privileges.
	"""
	err = check_admin_permission("user directory access")
	if err:
		return err

	data = extract_request_data(kwargs)
	role_filter = (data.get("role") or data.get("user_type") or data.get("type") or "all").strip().lower()
	status_filter = data.get("status") or data.get("enabled")
	payment_filter = (data.get("payment_status") or "").strip()
	search_query = (data.get("search") or data.get("query") or "").strip().lower()

	raw_page = data.get("page")
	raw_limit = data.get("limit") or data.get("page_size") or 50
	page = max(1, cint(raw_page)) if raw_page else 1
	limit = 0 if str(raw_limit).lower() in ("all", "0") else min(500, max(1, cint(raw_limit)))

	# 1. Fetch all Exhibitor registrations
	has_reg_ref_col = frappe.db.has_column("ConnectFest Registration", "referral_code")
	reg_fields = [
		"registration_id", "full_name", "email", "mobile_no", "company_name",
		"company_logo", "location", "is_bni_member", "region_name", "chapter_name",
		"industry", "segment", "source_of_info", "stall_number", "stall_category",
		"amount", "payment_status", "payment_mode", "razorpay_order_id",
		"razorpay_payment_id", "payment_date", "status", "creation", "modified",
		"bill", "gst"
	]
	if has_reg_ref_col:
		reg_fields.append("referral_code")
	exhibitor_records = frappe.get_all(
		"ConnectFest Registration",
		fields=reg_fields,
		order_by="creation desc",
		limit_page_length=0
	)
	exhibitors_by_email = {}
	for ex in exhibitor_records:
		if ex.email:
			exhibitors_by_email.setdefault(ex.email.strip().lower(), []).append(ex)

	# 2. Fetch all Visitor registrations
	visitor_records = frappe.get_all(
		"ConnectFest Visitor Registration",
		fields=[
			"registration_id", "full_name", "company_name", "visitor_image", "email", "mobile_no", "which_day",
			"source_of_info", "pass_code", "checked_in", "checked_in_at", "status", "creation", "modified",
			"area_of_interest"
		],
		order_by="creation desc",
		limit_page_length=0
	)
	visitors_by_email = {}
	for vis in visitor_records:
		if vis.email:
			visitors_by_email.setdefault(vis.email.strip().lower(), []).append(vis)

	# 3. Fetch all Frappe Users
	user_records = frappe.get_all(
		"User",
		filters={"name": ("not in", ["Guest"])},
		fields=[
			"name", "email", "first_name", "last_name", "full_name",
			"phone", "mobile_no", "enabled", "user_type", "user_image",
			"creation", "modified", "last_login", "last_active"
		],
		order_by="creation desc",
		limit_page_length=0
	)
	users_by_email = {u.name.strip().lower(): u for u in user_records}

	# 4. Fetch User Roles
	roles_by_user = {}
	role_rows = frappe.db.sql("""
		SELECT parent, role FROM `tabHas Role`
		WHERE parent != 'Guest'
	""", as_dict=True)
	for r in role_rows:
		roles_by_user.setdefault(r.parent.strip().lower(), []).append(r.role)

	# 5. Collect all currently Blocked stalls by user email / mobile
	blocked_stall_rows = frappe.get_all(
		"ConnectFest Stall",
		filters={"status": "Blocked"},
		fields=["name", "booked_by_email", "booked_by_mobile"],
		limit_page_length=0,
	)
	blocked_by_email = {}
	blocked_by_mobile = {}
	for bs in blocked_stall_rows:
		em = (bs.get("booked_by_email") or "").strip().lower()
		mob = "".join(filter(str.isdigit, str(bs.get("booked_by_mobile") or "")))[-10:]
		if em:
			blocked_by_email.setdefault(em, []).append(bs.name)
		if mob:
			blocked_by_mobile.setdefault(mob, []).append(bs.name)

	# 6. Collect all unique attendee identities (combining User, Exhibitor, Visitor)
	all_identities = set(users_by_email.keys()) | set(exhibitors_by_email.keys()) | set(visitors_by_email.keys())

	unified_users = []
	for email_key in all_identities:
		u_doc = users_by_email.get(email_key)
		ex_list = exhibitors_by_email.get(email_key, [])
		ex_doc = ex_list[0] if ex_list else None
		vis_list = visitors_by_email.get(email_key, [])
		vis_doc = vis_list[0] if vis_list else None
		user_roles = roles_by_user.get(email_key, [])
		is_admin = (
			email_key == "administrator"
			or "Administrator" in user_roles
			or "System Manager" in user_roles
		)
		perm_summary = _summarize_roles_fast(user_roles, super_admin_override=is_admin)
		is_sub_admin = (not is_admin) and perm_summary["is_sub_admin"]
		is_scanner_acc = (not is_admin) and perm_summary["is_scanner"]

		# Determine primary user category
		if is_admin:
			category = "Admin"
		elif is_sub_admin:
			category = "Sub Admin"
		elif is_scanner_acc:
			category = "Scanner"
		elif ex_doc:
			category = "Exhibitor"
		elif vis_doc:
			category = "Visitor"
		else:
			category = "Website User"

		candidate_names = [
			(ex_doc.full_name if ex_doc else ""),
			(vis_doc.full_name if vis_doc else ""),
			(u_doc.full_name if u_doc else ""),
		]
		full_name = ""
		for cn in candidate_names:
			if cn and "@" not in cn and cn.strip():
				full_name = cn.strip()
				break
		if not full_name:
			full_name = email_key.split("@")[0].replace(".", " ").replace("_", " ").title()

		mobile = (
			(u_doc.mobile_no or u_doc.phone if u_doc else "")
			or (ex_doc.mobile_no if ex_doc else "")
			or (vis_doc.mobile_no if vis_doc else "")
			or ""
		).strip()

		enabled = cint(u_doc.enabled) if u_doc else 1
		creation = str(u_doc.creation if u_doc else (ex_doc.creation if ex_doc else (vis_doc.creation if vis_doc else "")))
		last_login = str(u_doc.last_login if u_doc and u_doc.last_login else "")
		user_image = format_full_url((u_doc.user_image if u_doc else "") or (ex_doc.company_logo if ex_doc else "") or (vis_doc.visitor_image if vis_doc else "") or "")

		clean_user_mob = "".join(filter(str.isdigit, mobile))[-10:]
		user_blocked_stalls = []
		for st_name in (blocked_by_email.get(email_key, []) + (blocked_by_mobile.get(clean_user_mob, []) if clean_user_mob else [])):
			if st_name not in user_blocked_stalls:
				user_blocked_stalls.append(st_name)

		exhibitor_info = None
		if ex_list:
			latest_ex = ex_list[0]
			stalls_detail = [
				{
					"registration_id": r.registration_id,
					"stall_number": r.stall_number,
					"stall_category": r.stall_category,
					"amount": flt(r.amount),
					"payment_status": r.payment_status or "Pending",
					"payment_mode": r.get("payment_mode") or ("Cash" if (r.get("razorpay_payment_id") or "").startswith("CASH") else "Online"),
					"referral_code": r.get("referral_code") or None,
					"payment_date": str(r.payment_date or ""),
					"status": r.status or "Registered",
					"bill": r.get("bill") or "",
					"gst": r.get("gst") or "",
					"is_bni_member": bool(r.get("is_bni_member")),
					"region_name": r.get("region_name") or "",
					"chapter_name": r.get("chapter_name") or "",
					"industry": r.get("industry") or "",
					"segment": r.get("segment") or "",
					"source_of_info": r.get("source_of_info") or "",
					"creation": str(r.creation or ""),
				}
				for r in ex_list
			]
			all_stalls = [r.stall_number for r in ex_list if r.stall_number]
			total_stall_amount = sum(flt(r.amount) for r in ex_list)
			exhibitor_info = {
				"registration_id": latest_ex.registration_id,
				"company_name": latest_ex.company_name or "",
				"company_logo": format_full_url(latest_ex.company_logo or ""),
				"location": latest_ex.location or "",
				"bill": latest_ex.get("bill") or "",
				"gst": latest_ex.get("gst") or "",
				"is_bni_member": bool(latest_ex.get("is_bni_member")),
				"region_name": latest_ex.get("region_name") or "",
				"chapter_name": latest_ex.get("chapter_name") or "",
				"industry": latest_ex.get("industry") or "",
				"segment": latest_ex.get("segment") or "",
				"source_of_info": latest_ex.get("source_of_info") or "",
				"stall_number": ", ".join(all_stalls) if all_stalls else (latest_ex.stall_number or None),
				"stall_category": latest_ex.stall_category or None,
				"amount": total_stall_amount,
				"payment_status": latest_ex.payment_status or "Pending",
				"payment_mode": latest_ex.get("payment_mode") or ("Cash" if (latest_ex.get("razorpay_payment_id") or "").startswith("CASH") else "Online"),
				"referral_code": next((r.get("referral_code") for r in ex_list if r.get("referral_code")), None),
				"booked_via_referral": bool(any((r.get("payment_mode") == "Referral" or r.get("referral_code")) for r in ex_list)),
				"payment_date": str(latest_ex.payment_date or ""),
				"status": latest_ex.status or "Registered",
				"total_stalls": len(ex_list),
				"stalls_booked": all_stalls,
				"blocked_stalls": user_blocked_stalls,
				"blocked_stall_number": (", ".join(user_blocked_stalls)) if user_blocked_stalls else None,
				"stalls": stalls_detail,
			}

		visitor_info = None
		if vis_doc:
			visitor_info = {
				"registration_id": vis_doc.registration_id,
				"pass_code": vis_doc.pass_code or "",
				"company_name": vis_doc.get("company_name") or "",
				"visitor_image": format_full_url(vis_doc.visitor_image),
				"which_day": vis_doc.which_day or "Both days",
				"checked_in": cint(vis_doc.checked_in),
				"checked_in_at": str(vis_doc.checked_in_at or ""),
				"area_of_interest": vis_doc.get("area_of_interest") or "",
				"source_of_info": vis_doc.get("source_of_info") or "",
				"status": vis_doc.status or "Registered",
			}

		primary_bni = bool(ex_doc.get("is_bni_member")) if ex_doc else False
		primary_region = (ex_doc.get("region_name") if ex_doc else "") or ""
		primary_chapter = (ex_doc.get("chapter_name") if ex_doc else "") or ""
		primary_industry = (ex_doc.get("industry") if ex_doc else "") or ""
		primary_segment = (ex_doc.get("segment") if ex_doc else "") or ""
		primary_company = (ex_doc.company_name if ex_doc else (vis_doc.get("company_name") if vis_doc else "")) or ""
		primary_location = (ex_doc.location if ex_doc else "") or ""
		primary_source = (ex_doc.get("source_of_info") if ex_doc else (vis_doc.get("source_of_info") if vis_doc else "")) or ""
		primary_pay_mode = (ex_doc.get("payment_mode") or ("Cash" if (ex_doc.get("razorpay_payment_id") or "").startswith("CASH") else "Online")) if ex_doc else None
		all_user_stalls = [r.stall_number for r in ex_list if r.stall_number]

		user_entry = {
			"email": email_key,
			"full_name": full_name,
			"mobile_no": mobile,
			"user_type": category,
			"category": category,
			"company_name": primary_company,
			"company_logo": user_image,
			"location": primary_location,
			"bill": (ex_doc.get("bill") if ex_doc else "") or "",
			"gst": (ex_doc.get("gst") if ex_doc else "") or "",
			"area_of_interest": (vis_doc.get("area_of_interest") if vis_doc else "") or "",
			"is_bni_member": primary_bni,
			"region_name": primary_region,
			"chapter_name": primary_chapter,
			"industry": primary_industry,
			"segment": primary_segment,
			"source_of_info": primary_source,
			"payment_mode": primary_pay_mode,
			"payment_status": (ex_doc.payment_status if ex_doc else None),
			"booked_via_referral": bool(any((r.get("payment_mode") == "Referral" or r.get("referral_code")) for r in ex_list)),
			"referral_code": next((r.get("referral_code") for r in ex_list if r.get("referral_code")), None),
			"stall_count": len(ex_list),
			"stall_numbers": all_user_stalls,
			"stall_number": (", ".join(all_user_stalls)) if all_user_stalls else (ex_doc.stall_number if ex_doc else None),
			"blocked_stall_count": len(user_blocked_stalls),
			"blocked_stalls": user_blocked_stalls,
			"blocked_stall_number": (", ".join(user_blocked_stalls)) if user_blocked_stalls else None,
			"enabled": enabled,
			"is_active": bool(enabled),
			"user_image": user_image,
			"roles": user_roles or (["Website User"] if category != "Admin" else ["System Manager", "Administrator"]),
			"role_labels": perm_summary["role_labels"],
			"access": perm_summary["access"],
			"allowed_modules": perm_summary["allowed_modules"],
			"scanner_access": perm_summary["scanner_access"],
			"permissions": perm_summary["permissions"],
			"is_sub_admin": is_sub_admin,
			"is_scanner": is_scanner_acc,
			"referral_code_generate": bool(is_admin or perm_summary["permissions"].get("referral")),
			"creation": creation,
			"last_login": last_login,
			"exhibitor_details": exhibitor_info,
			"visitor_details": visitor_info,
		}
		unified_users.append(user_entry)

	# Global counts before filtering
	total_all = len(unified_users)
	total_exhibitors = sum(1 for u in unified_users if u["user_type"] == "Exhibitor")
	total_visitors = sum(1 for u in unified_users if u["user_type"] == "Visitor")
	total_admins = sum(1 for u in unified_users if u["user_type"] == "Admin")
	total_sub_admins = sum(1 for u in unified_users if u.get("is_sub_admin"))
	total_scanners = sum(1 for u in unified_users if u.get("is_scanner"))
	total_bni = sum(1 for u in unified_users if u.get("is_bni_member"))
	total_referral_bookings = sum(1 for u in unified_users if u.get("booked_via_referral"))
	active_count = sum(1 for u in unified_users if u["enabled"] == 1)
	disabled_count = sum(1 for u in unified_users if u["enabled"] == 0)

	# Apply Filters
	filtered_users = unified_users

	# 1. Role Filter
	if role_filter and role_filter not in ("all", "*"):
		if role_filter in ("exhibitor", "exhibitors"):
			filtered_users = [u for u in filtered_users if u["user_type"] == "Exhibitor"]
		elif role_filter in ("visitor", "visitors"):
			filtered_users = [u for u in filtered_users if u["user_type"] == "Visitor"]
		elif role_filter in ("admin", "admins", "administrator"):
			filtered_users = [u for u in filtered_users if u["user_type"] == "Admin"]
		elif role_filter in ("sub_admin", "sub_admins", "staff"):
			filtered_users = [u for u in filtered_users if u.get("is_sub_admin")]
		elif role_filter in ("scanner", "scanners"):
			filtered_users = [u for u in filtered_users if u.get("is_scanner")]
		elif role_filter in ("website_user", "general", "user"):
			filtered_users = [u for u in filtered_users if u["user_type"] == "Website User"]
		else:
			norm_rf = role_filter.lower().replace("-", "_")
			filtered_users = [
				u for u in filtered_users
				if norm_rf in (u.get("access") or [])
				or any(norm_rf == str(r).lower().replace(" ", "_") for r in (u.get("roles") or []))
			]

	# 2. Status Filter
	if status_filter is not None and str(status_filter).strip() != "":
		s_val = str(status_filter).strip().lower()
		target_en = 1 if s_val in ("1", "true", "active", "enabled") else 0
		filtered_users = [u for u in filtered_users if u["enabled"] == target_en]

	# 3. Payment Status Filter (Exhibitor specific)
	if payment_filter:
		filtered_users = [
			u for u in filtered_users
			if u.get("exhibitor_details") and (u["exhibitor_details"].get("payment_status") or "").lower() == payment_filter.lower()
		]

	# 4. Payment Mode Filter (Cash / Online)
	pay_mode_filter = (data.get("payment_mode") or "").strip().lower()
	if pay_mode_filter:
		filtered_users = [
			u for u in filtered_users
			if (u.get("payment_mode") or "").lower() == pay_mode_filter
		]

	# 5. BNI Member Filter
	bni_filter = data.get("is_bni_member") if data.get("is_bni_member") is not None else data.get("bni")
	if bni_filter is not None and str(bni_filter).strip() != "":
		b_val = str(bni_filter).strip().lower()
		target_bni = b_val in ("1", "true", "yes")
		filtered_users = [u for u in filtered_users if bool(u.get("is_bni_member")) == target_bni]

	# 5b. Referral Booking Filter
	ref_only_raw = data.get("booked_via_referral") if data.get("booked_via_referral") is not None else data.get("referral_only")
	if ref_only_raw is not None and str(ref_only_raw).strip() != "":
		target_ref = str(ref_only_raw).strip().lower() in ("1", "true", "yes")
		filtered_users = [u for u in filtered_users if bool(u.get("booked_via_referral")) == target_ref]

	# 6. Search Filter
	if search_query:
		q = search_query.lower()
		filtered_users = [
			u for u in filtered_users
			if (
				q in u["email"].lower()
				or q in u["full_name"].lower()
				or q in u["mobile_no"].lower()
				or q in (u.get("company_name") or "").lower()
				or q in (u.get("location") or "").lower()
				or q in (u.get("region_name") or "").lower()
				or q in (u.get("chapter_name") or "").lower()
				or q in (u.get("industry") or "").lower()
				or q in (u.get("segment") or "").lower()
				or q in (u.get("source_of_info") or "").lower()
				or q in (u.get("payment_mode") or "").lower()
				or q in (u.get("referral_code") or "").lower()
				or any(q in st.lower() for st in u.get("stall_numbers", []))
				or (u.get("stall_number") and q in u["stall_number"].lower())
				or (u.get("visitor_details") and q in (u["visitor_details"].get("pass_code") or "").lower())
			)
		]

	# Sort by creation desc
	filtered_users.sort(key=lambda x: x.get("creation") or "", reverse=True)

	total_filtered = len(filtered_users)

	# Pagination
	if limit > 0:
		start = (page - 1) * limit
		paginated_users = filtered_users[start:start + limit]
	else:
		paginated_users = filtered_users
		limit = total_filtered or 1

	total_pages = (total_filtered + limit - 1) // limit if limit > 0 else 1

	return {
		"status": "success",
		"total_users": total_filtered,
		"summary": {
			"total_all": total_all,
			"total_exhibitors": total_exhibitors,
			"total_visitors": total_visitors,
			"total_admins": total_admins,
			"total_sub_admins": total_sub_admins,
			"total_scanners": total_scanners,
			"total_bni_members": total_bni,
			"total_referral_bookings": total_referral_bookings,
			"active_users": active_count,
			"disabled_users": disabled_count,
		},
		"filters_applied": {
			"role": role_filter,
			"status": status_filter,
			"payment_status": payment_filter or None,
			"search": search_query or None,
		},
		"pagination": {
			"current_page": page,
			"page_size": limit,
			"total_items": total_filtered,
			"total_pages": total_pages,
			"has_next": page < total_pages,
			"has_prev": page > 1,
		},
		"users": paginated_users,
	}


@handle_api_errors("ConnectFest Admin Get User Details Error")
def admin_get_user_details(user_email=None, mobile_no=None, **kwargs):
	"""
	Admin API to get full details of a specific user by email or mobile number.
	"""
	err = check_admin_permission("user details access")
	if err:
		return err

	data = extract_request_data(kwargs)
	target_email = (user_email or data.get("user_email") or data.get("email") or "").strip().lower()
	target_mob = (mobile_no or data.get("mobile_no") or data.get("phone") or "").strip()

	if not target_email and not target_mob:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "user_email or mobile_no is required"}

	# Fetch via admin_get_all_users with search
	all_res = admin_get_all_users(search=target_email or target_mob, limit=10)
	users = all_res.get("users", [])

	matched = None
	for u in users:
		if target_email and u["email"].lower() == target_email:
			matched = u
			break
		if target_mob and u["mobile_no"] == target_mob:
			matched = u
			break

	if not matched:
		frappe.local.response["http_status_code"] = 404
		return {"status": "error", "message": "User not found. Please check your credentials or register first."}

	return {
		"status": "success",
		"user": matched,
	}


def request_contact_update(new_mobile_no=None, new_email=None, **kwargs):
	"""
	Initiates phone number or email address update with 2-minute OTP verification.
	Requires logged-in session.
	"""
	from connectfest.services.otp import OTP_CACHE_PREFIX, normalize_mobile
	import random
	import json
	try:
		sess_user, _ = resolve_authenticated_session_user(**kwargs)
		if not sess_user or sess_user == "Guest":
			frappe.local.response["http_status_code"] = 401
			return {"status": "unauthorized", "message": "Authentication required to update contact details."}

		data = extract_request_data(kwargs)
		new_mob = normalize_mobile(new_mobile_no or data.get("new_mobile_no") or data.get("new_phone"))
		new_em = (new_email or data.get("new_email") or "").strip().lower()

		if not new_mob and not new_em:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "Either new_mobile_no (10 digits) or new_email is required"}

		# Uniqueness validation
		if new_mob:
			if len(new_mob) != 10:
				frappe.local.response["http_status_code"] = 400
				return {"status": "error", "message": "Valid 10-digit mobile number is required"}
			existing_m = frappe.db.get_value("ConnectFest Registration", {"mobile_no": new_mob}, "name") or frappe.db.get_value("ConnectFest Visitor Registration", {"mobile_no": new_mob}, "name")
			if existing_m:
				frappe.local.response["http_status_code"] = 409
				return {"status": "error", "message": "This mobile number is already registered to another account!"}

		if new_em:
			if "@" not in new_em:
				frappe.local.response["http_status_code"] = 400
				return {"status": "error", "message": "Valid email address is required"}
			existing_e = frappe.db.exists("User", new_em)
			if existing_e:
				frappe.local.response["http_status_code"] = 409
				return {"status": "error", "message": "This email address is already registered to another account!"}

		cache = frappe.cache()
		target_val = new_mob or new_em
		cache_key = cache.make_key(f"{OTP_CACHE_PREFIX}update:{sess_user}")

		otp_code = f"{random.randint(100000, 999999)}"
		cache_data = {
			"otp": otp_code,
			"new_mobile_no": new_mob or None,
			"new_email": new_em or None,
		}
		cache.setex(cache_key, 120, json.dumps(cache_data))

		frappe.logger("connectfest").info(f"[ConnectFest Contact Update] OTP {otp_code} for user {sess_user} updating to {target_val}")

		return {
			"status": "success",
			"message": f"OTP sent to {target_val}. Valid for 2 minutes (120 seconds).",
			"new_mobile_no": new_mob or None,
			"new_email": new_em or None,
			"expires_in": "2 minutes",
			"expires_in_seconds": 120,
		}
	except Exception as e:
		return log_and_return_error("ConnectFest Contact Update Error", e)


def verify_and_update_contact(otp=None, **kwargs):
	"""
	Verifies the OTP and updates mobile number and/or email in Frappe User and Registration records.
	"""
	import json
	try:
		sess_user, _ = resolve_authenticated_session_user(**kwargs)
		if not sess_user or sess_user == "Guest":
			frappe.local.response["http_status_code"] = 401
			return {"status": "unauthorized", "message": "Authentication required to update contact details."}

		data = extract_request_data(kwargs)
		submitted_otp = str(otp or data.get("otp") or "").strip()

		if not submitted_otp:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "OTP is required"}

		import hmac
		from connectfest.services.otp import is_otp_blocked, increment_failed_attempts, clear_failed_attempts, trigger_block, MAX_OTP_ATTEMPTS

		blocked, mins_left = is_otp_blocked(f"contact:{sess_user}")
		if blocked:
			frappe.local.response["http_status_code"] = 429
			return {"status": "error", "message": f"Too many invalid OTP attempts. Try again in {mins_left} minute(s)."}

		cache = frappe.cache()
		cache_key = cache.make_key(f"{OTP_CACHE_PREFIX}update:{sess_user}")
		cached_raw = cache.get(cache_key)

		if not cached_raw:
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "OTP has expired! Please request a new OTP."}

		if isinstance(cached_raw, bytes):
			cached_raw = cached_raw.decode("utf-8")

		cached_data = json.loads(cached_raw)
		stored_otp = cached_data.get("otp")

		is_valid = bool(stored_otp and hmac.compare_digest(str(stored_otp), str(submitted_otp)))

		if not is_valid:
			attempts = increment_failed_attempts(f"contact:{sess_user}")
			if attempts >= MAX_OTP_ATTEMPTS:
				mins = trigger_block(f"contact:{sess_user}")
				frappe.local.response["http_status_code"] = 429
				return {"status": "error", "message": f"Too many invalid OTP attempts. Try again in {mins} minute(s)."}
			frappe.local.response["http_status_code"] = 400
			return {"status": "error", "message": "Invalid OTP."}

		clear_failed_attempts(f"contact:{sess_user}")
		try:
			cache.delete(cache_key)
		except Exception:
			pass

		new_mob = cached_data.get("new_mobile_no")
		new_em = cached_data.get("new_email")

		# Re-check uniqueness right before update to prevent race claims
		if new_mob:
			dup_m = frappe.db.get_value("User", {"mobile_no": new_mob}, "name")
			if dup_m and dup_m != sess_user:
				frappe.local.response["http_status_code"] = 409
				return {"status": "error", "message": "This mobile number is already registered to another account."}
		if new_em:
			dup_e = frappe.db.exists("User", new_em)
			if dup_e and new_em != sess_user.lower():
				frappe.local.response["http_status_code"] = 409
				return {"status": "error", "message": "This email address is already registered to another account."}

		# Apply Updates
		updated_fields = {}
		if new_mob:
			frappe.db.set_value("User", sess_user, "mobile_no", new_mob)
			frappe.db.set_value("User", sess_user, "phone", new_mob)
			if frappe.db.exists("ConnectFest Registration", {"email": sess_user}):
				frappe.db.set_value("ConnectFest Registration", {"email": sess_user}, "mobile_no", new_mob)
				from connectfest.services.common import update_registration_hmac
				for r_name in frappe.get_all("ConnectFest Registration", filters={"email": sess_user}, pluck="name"):
					update_registration_hmac(r_name)
			if frappe.db.exists("ConnectFest Visitor Registration", {"email": sess_user}):
				frappe.db.set_value("ConnectFest Visitor Registration", {"email": sess_user}, "mobile_no", new_mob)
			updated_fields["mobile_no"] = new_mob

		if new_em:
			frappe.db.set_value("User", sess_user, "email", new_em)
			if frappe.db.exists("ConnectFest Registration", {"email": sess_user}):
				frappe.db.set_value("ConnectFest Registration", {"email": sess_user}, "email", new_em)
				from connectfest.services.common import update_registration_hmac
				for r_name in frappe.get_all("ConnectFest Registration", filters={"email": new_em}, pluck="name"):
					update_registration_hmac(r_name)
			if frappe.db.exists("ConnectFest Visitor Registration", {"email": sess_user}):
				frappe.db.set_value("ConnectFest Visitor Registration", {"email": sess_user}, "email", new_em)
			updated_fields["email"] = new_em

		frappe.db.commit()

		return {
			"status": "success",
			"message": "Contact details updated successfully with OTP verification!",
			"user": sess_user,
			"updated_fields": updated_fields
		}
	except Exception as e:
		return log_and_return_error("ConnectFest Contact Verify Error", e)


def update_profile(**kwargs):
	"""
	Secure, Complete & Highly Optimized Edit Profile API for logged-in attendees (Exhibitors & Visitors).
	Supports all ConnectFest Registration fields:
	- Exhibitor: full_name, company_name, company_logo, location, bill, gst,
	             is_bni_member, region_name, chapter_name, industry, segment, source_of_info
	- Visitor:   full_name, visitor_image, which_day, area_of_interest, source_of_info

	Optimizations & Security:
	- Fast User resolution (session user or attendee lookup with Anti-IDOR).
	- Single-query registration lookup across email & mobile_no.
	- Fast batch SQL update for all registrations belonging to the user.
	- Automatic sync to tabConnectFest Stall (booked_by_name, booked_by_company) and Redis cache invalidation.
	- Direct sync to tabUser (full_name, user_image).
	- Instant Redis cache refresh for digital passes and stall booking details.
	- Returns refreshed full profile & dashboard directly.
	"""
	from connectfest.services.common import (
		check_rate_limit,
		parse_boolean,
		save_image_from_base64_or_url,
		set_cached_record,
		get_cached_record,
		STALL_CACHE_PREFIX,
		VISITOR_CACHE_PREFIX,
		extract_request_data,
	)
	from connectfest.services.passes import get_my_dashboard
	from connectfest.services.stalls import invalidate_stalls_cache
	from frappe.utils import strip_html

	try:
		data = extract_request_data(kwargs)
		sess_user, _ = resolve_authenticated_session_user(**kwargs)
		is_sess_logged_in = bool(sess_user and sess_user != "Guest")
		if not is_sess_logged_in:
			frappe.local.response["http_status_code"] = 401
			return {
				"status": "unauthorized",
				"message": "Authentication required! Please log in to edit your profile.",
			}

		is_admin = is_admin_user(sess_user)

		# 1. Resolve Target User
		target_user = sess_user.lower()
		req_email = (data.get("email") or data.get("user") or data.get("user_email") or "").strip().lower()
		req_mob = (data.get("mobile_no") or data.get("phone") or "").strip()

		if req_email and req_email != target_user:
			if not is_admin:
				frappe.local.response["http_status_code"] = 403
				return {
					"status": "forbidden",
					"message": "Access Denied: You are not authorized to modify another attendee's profile.",
				}
			target_user = req_email

		# 2. Rate Limit (30 req/min)
		rate_key = f"update_profile:{target_user}"
		if not check_rate_limit(rate_key, limit=30, window_secs=60):
			frappe.local.response["http_status_code"] = 429
			return {
				"status": "error",
				"message": "Too many profile update requests. Please wait a minute before trying again.",
			}

		# 3. Retrieve user record if exists
		user_vals = frappe.db.get_value("User", target_user, ["name", "email", "mobile_no", "phone", "full_name"], as_dict=True) if frappe.db.exists("User", target_user) else None
		current_mob = ((user_vals.get("mobile_no") or user_vals.get("phone")) if user_vals else "") or req_mob or ""

		# 4. Identity Lock: Disallow modifying mobile_no without OTP verification for non-admin
		if req_mob and current_mob and req_mob != current_mob and not is_admin:
			frappe.local.response["http_status_code"] = 400
			return {
				"status": "error",
				"message": "Mobile number can only be updated after OTP verification.",
			}

		# 5. Extract and Sanitize Whitelisted Profile Fields
		updated_fields = {}
		updates_exhibitor = {}
		updates_visitor = {}
		updates_user = {}

		# Full Name
		raw_name = data.get("full_name") if data.get("full_name") is not None else data.get("name")
		if raw_name is not None:
			clean_name = strip_html(str(raw_name)).strip()[:140]
			if clean_name:
				parts = clean_name.split(" ", 1)
				updates_user["first_name"] = parts[0]
				updates_user["last_name"] = parts[1] if len(parts) > 1 else ""
				updates_user["full_name"] = clean_name
				updates_exhibitor["full_name"] = clean_name
				updates_visitor["full_name"] = clean_name
				updated_fields["full_name"] = clean_name

		# Company Name
		raw_company = data.get("company_name")
		if raw_company is not None:
			clean_company = strip_html(str(raw_company)).strip()[:140]
			updates_exhibitor["company_name"] = clean_company
			updates_visitor["company_name"] = clean_company
			updated_fields["company_name"] = clean_company

		# Company Logo
		raw_logo = data.get("company_logo") if data.get("company_logo") is not None else data.get("logo")
		if raw_logo is not None:
			prefix = f"logo_{target_user.split('@')[0][:8]}" if "@" in target_user else "logo"
			saved_logo_url = save_image_from_base64_or_url(str(raw_logo), file_name_prefix=prefix)
			if saved_logo_url:
				updates_exhibitor["company_logo"] = saved_logo_url
				updates_user["user_image"] = saved_logo_url
				updated_fields["company_logo"] = saved_logo_url

		# Location / City
		raw_loc = data.get("location") if data.get("location") is not None else data.get("city")
		if raw_loc is not None:
			clean_loc = strip_html(str(raw_loc)).strip()[:140]
			updates_exhibitor["location"] = clean_loc
			updated_fields["location"] = clean_loc

		# Bill (Billing Name / Invoicing To)
		raw_bill = data.get("bill") if data.get("bill") is not None else (data.get("billing_name") or data.get("bill_to"))
		if raw_bill is not None:
			clean_bill = strip_html(str(raw_bill)).strip()[:140]
			updates_exhibitor["bill"] = clean_bill
			updated_fields["bill"] = clean_bill

		# GST (GSTIN Number)
		raw_gst = data.get("gst") if data.get("gst") is not None else (data.get("gst_number") or data.get("gstin"))
		if raw_gst is not None:
			clean_gst = strip_html(str(raw_gst)).strip().upper()[:25]
			updates_exhibitor["gst"] = clean_gst
			updated_fields["gst"] = clean_gst

		# Industry & Segment
		raw_ind = data.get("industry")
		if raw_ind is not None:
			clean_ind = strip_html(str(raw_ind)).strip()[:100]
			updates_exhibitor["industry"] = clean_ind
			updated_fields["industry"] = clean_ind

		raw_seg = data.get("segment")
		if raw_seg is not None:
			clean_seg = strip_html(str(raw_seg)).strip()[:100]
			updates_exhibitor["segment"] = clean_seg
			updated_fields["segment"] = clean_seg

		# BNI Details - Strictly verified ONLY against 'ConnectFest BNI Member' DocType!
		if "is_bni_member" in data:
			raw_val = 1 if parse_boolean(data.get("is_bni_member")) else 0
			if frappe.db.has_column("ConnectFest Registration", "claimed_bni_member"):
				updates_exhibitor["claimed_bni_member"] = raw_val
			updated_fields["claimed_bni_member"] = bool(raw_val)

			from connectfest.services.bni_members import is_valid_bni_member
			chk_mob = current_mob or frappe.db.get_value("ConnectFest Registration", {"email": target_user}, "mobile_no")
			chk_name = (
				clean_name
				if "clean_name" in locals() and clean_name
				else (frappe.db.get_value("User", target_user, "full_name") or frappe.db.get_value("ConnectFest Registration", {"email": target_user}, "full_name"))
			)
			is_bni, _ = is_valid_bni_member(mobile_no=chk_mob, email=target_user, name=chk_name)
			bni_val = 1 if is_bni else 0
			updates_exhibitor["is_bni_member"] = bni_val
			updated_fields["is_bni_member"] = bool(bni_val)

		raw_reg = data.get("region_name")
		if raw_reg is not None:
			clean_reg = strip_html(str(raw_reg)).strip()[:100]
			updates_exhibitor["region_name"] = clean_reg
			updated_fields["region_name"] = clean_reg

		raw_chap = data.get("chapter_name")
		if raw_chap is not None:
			clean_chap = strip_html(str(raw_chap)).strip()[:100]
			updates_exhibitor["chapter_name"] = clean_chap
			updated_fields["chapter_name"] = clean_chap

		# Source of Info
		raw_source = data.get("source_of_info") if data.get("source_of_info") is not None else data.get("source")
		if raw_source is not None:
			clean_src = strip_html(str(raw_source)).strip()[:100]
			updates_exhibitor["source_of_info"] = clean_src
			updates_visitor["source_of_info"] = clean_src
			updated_fields["source_of_info"] = clean_src

		# Visitor Specific Fields
		raw_v_img = data.get("visitor_image") if data.get("visitor_image") is not None else data.get("image")
		if raw_v_img is not None:
			prefix = f"vis_{target_user.split('@')[0][:8]}" if "@" in target_user else "visitor"
			saved_vis_img = save_image_from_base64_or_url(str(raw_v_img), file_name_prefix=prefix)
			if saved_vis_img:
				updates_visitor["visitor_image"] = saved_vis_img
				if "user_image" not in updates_user:
					updates_user["user_image"] = saved_vis_img
				updated_fields["visitor_image"] = saved_vis_img
				# Also sync as pass_1_image for exhibitor if not explicitly provided
				if "pass_1_image" not in updates_exhibitor:
					updates_exhibitor["pass_1_image"] = saved_vis_img

		raw_p1 = data.get("pass_1_image") or data.get("photo") or data.get("avatar")
		if raw_p1 is not None:
			prefix = f"p1_{target_user.split('@')[0][:8]}" if "@" in target_user else "pass1"
			saved_p1 = save_image_from_base64_or_url(str(raw_p1), file_name_prefix=prefix)
			if saved_p1:
				updates_exhibitor["pass_1_image"] = saved_p1
				if "user_image" not in updates_user:
					updates_user["user_image"] = saved_p1
				updated_fields["pass_1_image"] = saved_p1

		visitor_day = data.get("which_day")
		valid_days = ["20 Feb", "21 Feb", "Both days", "Day 1", "Day 2"]
		if visitor_day and str(visitor_day).strip() in valid_days:
			clean_day = str(visitor_day).strip()
			if clean_day == "Day 1":
				clean_day = "20 Feb"
			elif clean_day == "Day 2":
				clean_day = "21 Feb"
			updates_visitor["which_day"] = clean_day
			updated_fields["which_day"] = clean_day

		raw_interest = data.get("area_of_interest")
		if raw_interest is not None:
			clean_int = strip_html(str(raw_interest)).strip()[:255]
			updates_visitor["area_of_interest"] = clean_int
			updated_fields["area_of_interest"] = clean_int

		if not updated_fields:
			return {
				"status": "unchanged",
				"message": "No valid profile fields provided for update.",
				"user": target_user,
			}

		cache = frappe.cache()

		# 6. Apply Updates to User Record (tabUser)
		if updates_user and user_vals:
			u_clauses = [f"`{k}` = %({k})s" for k in updates_user.keys()]
			u_params = dict(updates_user)
			u_params["user"] = target_user
			frappe.db.sql(f"UPDATE `tabUser` SET {', '.join(u_clauses)} WHERE name = %(user)s", u_params)

		# 7. Apply Updates to ConnectFest Exhibitor Registration(s)
		ex_regs = frappe.db.sql("""
			SELECT name, registration_id, stall_number
			FROM `tabConnectFest Registration`
			WHERE (email = %s OR (mobile_no = %s AND %s != ''))
		""", (target_user, current_mob, current_mob), as_dict=True)

		if updates_exhibitor and ex_regs:
			reg_names = [r["name"] for r in ex_regs]
			set_clauses = [f"`{k}` = %({k})s" for k in updates_exhibitor.keys()]
			query_params = dict(updates_exhibitor)
			query_params["names"] = tuple(reg_names)
			frappe.db.sql(f"""
				UPDATE `tabConnectFest Registration`
				SET {', '.join(set_clauses)}
				WHERE name IN %(names)s
			""", query_params)

			# Fast cache refresh
			for r in ex_regs:
				reg_id = r["registration_id"]
				cached = get_cached_record(cache, f"{STALL_CACHE_PREFIX}{reg_id}") or {}
				cached.update(updates_exhibitor)
				set_cached_record(cache, f"{STALL_CACHE_PREFIX}{reg_id}", cached)
				if r["name"] != reg_id:
					set_cached_record(cache, f"{STALL_CACHE_PREFIX}{r['name']}", cached)

			# Sync to Booked Stalls
			stall_nums = [r["stall_number"] for r in ex_regs if r.get("stall_number")]
			if stall_nums and ("company_name" in updates_exhibitor or "full_name" in updates_exhibitor):
				stall_set = []
				stall_params = {"stalls": tuple(stall_nums)}
				if "company_name" in updates_exhibitor:
					stall_set.append("`booked_by_company` = %(comp)s")
					stall_params["comp"] = updates_exhibitor["company_name"]
				if "full_name" in updates_exhibitor:
					stall_set.append("`booked_by_name` = %(fn)s")
					stall_params["fn"] = updates_exhibitor["full_name"]
				if stall_set:
					frappe.db.sql(f"""
						UPDATE `tabConnectFest Stall`
						SET {', '.join(stall_set)}
						WHERE name IN %(stalls)s
					""", stall_params)
				invalidate_stalls_cache()

			# Regenerate Exhibitor Badge Pass image if logo, name or company changed
			if any(k in updates_exhibitor for k in ("company_logo", "full_name", "company_name", "pass_1_image")):
				try:
					from connectfest.services.exhibitor_badge import generate_exhibitor_badge_image
					for r in ex_regs:
						full_r = frappe.db.get_value("ConnectFest Registration", r["name"], [
							"name", "registration_id", "full_name", "company_name", "company_logo",
							"location", "stall_number", "stall_category", "payment_status", "pass_code",
							"qr_payload", "is_bni_member", "is_cnr_member", "pass_1_image", "exhibitor_pass_url"
						], as_dict=True)
						if full_r and full_r.get("stall_number") and full_r.get("payment_status") == "Paid":
							new_eb = generate_exhibitor_badge_image(full_r, pass_index=1)
							if new_eb:
								frappe.db.set_value("ConnectFest Registration", r["name"], "exhibitor_pass_url", new_eb)
				except Exception:
					pass

		# 8. Apply Updates to ConnectFest Visitor Registration(s)
		vis_regs = frappe.db.sql("""
			SELECT name, registration_id
			FROM `tabConnectFest Visitor Registration`
			WHERE (email = %s OR (mobile_no = %s AND %s != ''))
		""", (target_user, current_mob, current_mob), as_dict=True)

		if updates_visitor and vis_regs:
			vis_names = [v["name"] for v in vis_regs]
			v_clauses = [f"`{k}` = %({k})s" for k in updates_visitor.keys()]
			v_params = dict(updates_visitor)
			v_params["names"] = tuple(vis_names)
			frappe.db.sql(f"""
				UPDATE `tabConnectFest Visitor Registration`
				SET {', '.join(v_clauses)}
				WHERE name IN %(names)s
			""", v_params)

			for v in vis_regs:
				v_id = v["registration_id"]
				v_cached = get_cached_record(cache, f"{VISITOR_CACHE_PREFIX}{v_id}") or {}
				v_cached.update(updates_visitor)
				set_cached_record(cache, f"{VISITOR_CACHE_PREFIX}{v_id}", v_cached)

			# Regenerate visitor badge pass image if photo, name, or company changed
			if any(k in updates_visitor for k in ("visitor_image", "full_name", "company_name", "which_day")):
				try:
					from connectfest.services.visitor_badge import generate_visitor_badge_image
					for v in vis_regs:
						full_v = frappe.db.get_value("ConnectFest Visitor Registration", v["name"], [
							"name", "registration_id", "full_name", "company_name", "visitor_image",
							"pass_code", "qr_payload", "which_day"
						], as_dict=True)
						if full_v:
							new_b = generate_visitor_badge_image(full_v)
							if new_b:
								frappe.db.set_value("ConnectFest Visitor Registration", v["name"], "visitor_image_pass", new_b)
				except Exception:
					pass

		# 8b. Apply Updates to ConnectFest BNI Event Registration(s)
		evt_regs = frappe.db.sql("""
			SELECT name FROM `tabConnectFest BNI Event Registration`
			WHERE (email = %s OR (mobile_no = %s AND %s != ''))
		""", (target_user, current_mob, current_mob), as_dict=True)
		if evt_regs and ("full_name" in updated_fields or "company_name" in updated_fields):
			evt_names = [e["name"] for e in evt_regs]
			evt_clauses = []
			evt_params = {"names": tuple(evt_names)}
			if "full_name" in updated_fields:
				evt_clauses.append("`full_name` = %(fn)s")
				evt_params["fn"] = updated_fields["full_name"]
			if "company_name" in updated_fields:
				evt_clauses.append("`company_name` = %(cn)s")
				evt_params["cn"] = updated_fields["company_name"]
			if evt_clauses:
				frappe.db.sql(f"""
					UPDATE `tabConnectFest BNI Event Registration`
					SET {', '.join(evt_clauses)}
					WHERE name IN %(names)s
				""", evt_params)

			# Regenerate Event Badge Pass image if name or company changed
			try:
				from connectfest.services.event_badge import generate_event_badge_image
				for e in evt_regs:
					full_e = frappe.db.get_value("ConnectFest BNI Event Registration", e["name"], [
						"name", "registration_id", "full_name", "company_name", "chapter_name",
						"region_name", "location", "industry", "segment", "event_name",
						"pass_code", "qr_payload"
					], as_dict=True)
					if full_e:
						new_evb = generate_event_badge_image(full_e)
						if new_evb and frappe.db.has_column("ConnectFest BNI Event Registration", "event_pass_url"):
							frappe.db.set_value("ConnectFest BNI Event Registration", e["name"], "event_pass_url", new_evb)
			except Exception:
				pass

		frappe.db.commit()

		# 9. Return Refreshed Profile & Dashboard
		from connectfest.services.auth import get_current_user_profile
		refreshed_profile = get_current_user_profile(email=target_user)
		refreshed_dashboard = get_my_dashboard(email=target_user)

		return {
			"status": "success",
			"message": "Profile updated successfully!",
			"user": target_user,
			"updated_fields": updated_fields,
			"profile": refreshed_profile,
			"dashboard": refreshed_dashboard,
		}
	except Exception as e:
		return log_and_return_error("ConnectFest Profile Update Error", e)


edit_profile = update_profile



def cleanup_user_registrations_and_stalls(user_email=None, user_mobile=None):
	"""
	Core cascade cleanup function:
	Given a user's email and/or mobile number:
	1. Releases all stalls allocated to their registrations back to 'Available' (clearing locks).
	2. Deletes all their ConnectFest Registration records.
	3. Deletes all their ConnectFest Visitor Registration records.
	4. Resets any stalls where booked_by_email matches user_email.
	5. Clears Redis caches and hold locks.
	"""
	clean_email = (user_email or "").strip().lower()
	clean_mob = (user_mobile or "").strip()

	if not clean_email and not clean_mob:
		return {"released_stalls": [], "deleted_exhibitors": 0, "deleted_visitors": 0}

	released_stalls = []
	deleted_exhibitors = 0
	deleted_visitors = 0
	cache = frappe.cache()

	# 1. Fetch all Exhibitor Registrations
	conditions = []
	params = {}
	if clean_email:
		conditions.append("email = %(email)s")
		params["email"] = clean_email
	if clean_mob:
		conditions.append("mobile_no = %(mobile)s")
		params["mobile"] = clean_mob

	where_str = " OR ".join(conditions)

	ex_regs = frappe.db.sql(f"""
		SELECT name, registration_id, email, mobile_no, stall_number
		FROM `tabConnectFest Registration`
		WHERE {where_str}
	""", params, as_dict=True)

	for reg in ex_regs:
		stall_num = reg.get("stall_number")
		if stall_num and frappe.db.exists("ConnectFest Stall", stall_num):
			try:
				stall = frappe.get_doc("ConnectFest Stall", stall_num)
				stall.status = "Available"
				stall.booked_by_registration = None
				stall.booked_by_name = None
				stall.booked_by_company = None
				stall.booked_by_email = None
				stall.booked_by_mobile = None
				stall.hold_token = None
				stall.hold_expires_at = None
				stall.payment_mode = None
				stall.save(ignore_permissions=True)
				released_stalls.append(stall_num)
			except Exception:
				pass

			# Clear redis locks
			try:
				cache.delete(cache.make_key(f"connectfest:stall_lock:{stall_num}"))
				cache.delete_keys(f"cf:stall_lock:{stall_num}*")
			except Exception:
				pass

		# Delete registration doc
		try:
			frappe.delete_doc("ConnectFest Registration", reg.name, ignore_permissions=True, force=True)
			deleted_exhibitors += 1
		except Exception:
			frappe.db.sql("DELETE FROM `tabConnectFest Registration` WHERE name = %s", (reg.name,))
			deleted_exhibitors += 1

	# 2. Direct Stall check by booked_by_email or booked_by_mobile (in case stall was booked without registration doc)
	direct_stalls = frappe.db.sql(f"""
		SELECT stall_number FROM `tabConnectFest Stall`
		WHERE (booked_by_email = %(email)s OR (booked_by_mobile = %(mobile)s AND %(mobile)s != ''))
	""", {"email": clean_email, "mobile": clean_mob}, as_dict=True)

	for ds in direct_stalls:
		s_num = ds["stall_number"]
		if s_num not in released_stalls and frappe.db.exists("ConnectFest Stall", s_num):
			try:
				stall = frappe.get_doc("ConnectFest Stall", s_num)
				stall.status = "Available"
				stall.booked_by_registration = None
				stall.booked_by_name = None
				stall.booked_by_company = None
				stall.booked_by_email = None
				stall.booked_by_mobile = None
				stall.hold_token = None
				stall.hold_expires_at = None
				stall.payment_mode = None
				stall.save(ignore_permissions=True)
				released_stalls.append(s_num)
				cache.delete(cache.make_key(f"connectfest:stall_lock:{s_num}"))
				cache.delete_keys(f"cf:stall_lock:{s_num}*")
			except Exception:
				pass

	# 3. Fetch and Delete all Visitor Registrations
	vis_regs = frappe.db.sql(f"""
		SELECT name, registration_id
		FROM `tabConnectFest Visitor Registration`
		WHERE {where_str}
	""", params, as_dict=True)

	for vr in vis_regs:
		try:
			frappe.delete_doc("ConnectFest Visitor Registration", vr.name, ignore_permissions=True, force=True)
			deleted_visitors += 1
		except Exception:
			frappe.db.sql("DELETE FROM `tabConnectFest Visitor Registration` WHERE name = %s", (vr.name,))
			deleted_visitors += 1

	deleted_bni_events = 0
	bni_regs = frappe.db.sql(f"""
		SELECT name, registration_id
		FROM `tabConnectFest BNI Event Registration`
		WHERE {where_str}
	""", params, as_dict=True)

	for br in bni_regs:
		try:
			frappe.delete_doc("ConnectFest BNI Event Registration", br.name, ignore_permissions=True, force=True)
			deleted_bni_events += 1
		except Exception:
			frappe.db.sql("DELETE FROM `tabConnectFest BNI Event Registration` WHERE name = %s", (br.name,))
			deleted_bni_events += 1

	if released_stalls:
		try:
			from connectfest.services.stalls import invalidate_stalls_cache
			invalidate_stalls_cache()
		except Exception:
			pass

	try:
		if not getattr(frappe.db, "_disable_transaction_control", 0):
			frappe.db.commit()
	except Exception:
		pass

	# Clear user cache
	try:
		if clean_email:
			cache.delete_keys(f"cf:user:{clean_email}*")
			cache.delete_keys(f"cf:reg:*{clean_email}*")
	except Exception:
		pass

	frappe.clear_cache()

	return {
		"released_stalls": list(set(released_stalls)),
		"deleted_exhibitors": deleted_exhibitors,
		"deleted_visitors": deleted_visitors,
		"deleted_bni_events": deleted_bni_events,
	}


def on_user_trash(doc, method=None):
	"""
	Frappe DocEvent Hook: Triggers when ANY User document is deleted in Frappe.
	Cascades deletion to their registrations and releases all their booked stalls.
	"""
	# Never wipe for system Administrator or Guest
	if doc.name in ("Administrator", "Guest"):
		return

	user_email = (doc.name or doc.email or "").strip().lower()
	user_mobile = (doc.mobile_no or doc.phone or "").strip()
	cleanup_user_registrations_and_stalls(user_email=user_email, user_mobile=user_mobile)


@handle_api_errors("ConnectFest Admin Delete User Error")
def admin_delete_user(**kwargs):
	"""
	Admin API: Complete single or bulk user deletion with automatic cascade cleanup.
	Accepts single email/mobile_no OR bulk lists (emails, user_emails, users, mobile_numbers, or comma-separated).
	"""
	err = check_admin_permission("delete user", **kwargs)
	if err:
		return err

	data = extract_request_data(kwargs)
	sess_user, _ = resolve_authenticated_session_user(**kwargs)
	resolved_sess = (_resolve_user_doc_name(sess_user) or sess_user or "").strip().lower()

	raw_bulk_emails = (
		data.get("emails")
		or data.get("user_emails")
		or data.get("users")
		or kwargs.get("emails")
		or kwargs.get("user_emails")
		or kwargs.get("users")
	)
	raw_bulk_mobs = (
		data.get("mobile_numbers")
		or data.get("mobiles")
		or data.get("phones")
		or kwargs.get("mobile_numbers")
	)
	raw_single_email = (data.get("email") or data.get("user_email") or data.get("user") or data.get("user_id") or data.get("name") or "")
	raw_single_mob = (data.get("mobile_no") or data.get("phone") or "")

	targets = []
	seen_keys = set()

	def _add_target(em_val="", mob_val=""):
		em = str(em_val or "").strip().lower()
		mob = str(mob_val or "").strip()
		if not em and not mob:
			return
		key = f"e:{em}|m:{mob}"
		if key not in seen_keys:
			seen_keys.add(key)
			targets.append((em, mob))

	if raw_bulk_emails:
		items = raw_bulk_emails if isinstance(raw_bulk_emails, (list, tuple)) else str(raw_bulk_emails).split(",")
		for item in items:
			if isinstance(item, dict):
				_add_target(item.get("email") or item.get("user_email") or item.get("user"), item.get("mobile_no") or item.get("phone"))
			else:
				s = str(item or "").strip()
				if "@" in s or (s and not any(ch.isdigit() for ch in s)):
					_add_target(em_val=s)
				elif s:
					_add_target(mob_val=s)

	if raw_bulk_mobs:
		items = raw_bulk_mobs if isinstance(raw_bulk_mobs, (list, tuple)) else str(raw_bulk_mobs).split(",")
		for item in items:
			if isinstance(item, dict):
				_add_target(item.get("email") or item.get("user_email"), item.get("mobile_no") or item.get("phone"))
			else:
				_add_target(mob_val=str(item or "").strip())

	if not targets:
		if isinstance(raw_single_email, (list, tuple)) or "," in str(raw_single_email):
			items = raw_single_email if isinstance(raw_single_email, (list, tuple)) else str(raw_single_email).split(",")
			for item in items:
				_add_target(em_val=item)
		elif isinstance(raw_single_mob, (list, tuple)) or "," in str(raw_single_mob):
			items = raw_single_mob if isinstance(raw_single_mob, (list, tuple)) else str(raw_single_mob).split(",")
			for item in items:
				_add_target(mob_val=item)
		else:
			_add_target(em_val=raw_single_email, mob_val=raw_single_mob)

	if not targets:
		frappe.local.response["http_status_code"] = 400
		return {"status": "error", "message": "User email(s) or mobile number(s) required for deletion."}

	is_single = (
		len(targets) == 1
		and not raw_bulk_emails
		and not raw_bulk_mobs
		and not isinstance(raw_single_email, (list, tuple))
		and not isinstance(raw_single_mob, (list, tuple))
		and "," not in str(raw_single_email)
		and "," not in str(raw_single_mob)
	)

	deleted_users = []
	skipped_users = []
	not_found = []
	all_released_stalls = []
	total_ex = 0
	total_vis = 0
	total_bni = 0

	for t_email, t_mob in targets:
		if not t_email and t_mob:
			t_email = (
				frappe.db.get_value("ConnectFest Registration", {"mobile_no": t_mob}, "email")
				or frappe.db.get_value("ConnectFest Visitor Registration", {"mobile_no": t_mob}, "email")
				or frappe.db.get_value("ConnectFest BNI Event Registration", {"mobile_no": t_mob}, "email")
				or frappe.db.get_value("User", {"mobile_no": t_mob}, "name")
				or frappe.db.get_value("User", {"phone": t_mob}, "name")
				or ""
			).strip().lower()

		if t_email in ("administrator", "guest"):
			if is_single:
				frappe.local.response["http_status_code"] = 403
				return {"status": "error", "message": "System user accounts cannot be deleted!"}
			skipped_users.append({"target": t_email or t_mob, "reason": "System core account"})
			continue

		resolved_user = _resolve_user_doc_name(t_email) if t_email else None
		if resolved_user and resolved_sess and resolved_user.lower() == resolved_sess:
			if is_single:
				frappe.local.response["http_status_code"] = 400
				return {"status": "error", "message": "You cannot delete your own account."}
			skipped_users.append({"target": t_email, "reason": "Cannot delete own account"})
			continue

		if resolved_user and frappe.db.exists("User", resolved_user) and not t_mob:
			t_mob = (frappe.db.get_value("User", resolved_user, "mobile_no") or frappe.db.get_value("User", resolved_user, "phone") or "").strip()

		cleanup_res = cleanup_user_registrations_and_stalls(user_email=t_email or resolved_user, user_mobile=t_mob)

		user_deleted = False
		if resolved_user and frappe.db.exists("User", resolved_user):
			revoke_auth_token(user=resolved_user)
			_sync_user_scanner_cache(resolved_user, [])
			frappe.delete_doc("User", resolved_user, ignore_permissions=True, force=True)
			user_deleted = True

		any_deleted = bool(user_deleted or cleanup_res["deleted_exhibitors"] or cleanup_res["deleted_visitors"] or cleanup_res.get("deleted_bni_events"))
		if any_deleted:
			deleted_users.append(t_email or resolved_user or t_mob)
			total_ex += cleanup_res["deleted_exhibitors"]
			total_vis += cleanup_res["deleted_visitors"]
			total_bni += cleanup_res.get("deleted_bni_events", 0)
			for st in cleanup_res["released_stalls"]:
				if st not in all_released_stalls:
					all_released_stalls.append(st)
		else:
			not_found.append(t_email or t_mob)

		if is_single:
			frappe.db.commit()
			return {
				"status": "success",
				"message": f"User '{t_email or t_mob}' and all associated bookings have been successfully deleted.",
				"user": t_email or resolved_user,
				"user_account_deleted": user_deleted,
				"exhibitors_deleted": cleanup_res["deleted_exhibitors"],
				"visitors_deleted": cleanup_res["deleted_visitors"],
				"bni_events_deleted": cleanup_res.get("deleted_bni_events", 0),
				"released_stalls": cleanup_res["released_stalls"],
			}

	frappe.db.commit()
	return {
		"status": "success",
		"message": f"Successfully deleted {len(deleted_users)} user(s) and their associated bookings.",
		"deleted_count": len(deleted_users),
		"deleted_users": deleted_users,
		"exhibitors_deleted": total_ex,
		"visitors_deleted": total_vis,
		"bni_events_deleted": total_bni,
		"released_stalls": all_released_stalls,
		"skipped_users": skipped_users,
		"not_found": not_found,
	}

