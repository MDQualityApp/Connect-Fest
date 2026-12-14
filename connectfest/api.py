"""
ConnectFest 2027 - Modular Backend API Gateway
Structured modular services:
- connectfest.services.common: Constants, Redis cache/lock keys, payload parsers
- connectfest.services.pricing: Dynamic admin pricing & tier price calculation
- connectfest.services.auth: Frappe User provisioning, attendee login, and profile
- connectfest.services.stalls: 220 stall inventory, theatre seat locking, admin block
- connectfest.services.registration: Exhibitor & Visitor registration, stall selection
- connectfest.services.payments: Razorpay test/live checkout, preview, finalize
- connectfest.services.passes: Digital QR pass verification & attendee dashboard
- connectfest.services.queue: Redis in-memory ingestion & bulk MariaDB flush
"""

import frappe
from connectfest.services.common import (
	STALL_QUEUE_KEY,
	VISITOR_QUEUE_KEY,
	STALL_CACHE_PREFIX,
	VISITOR_CACHE_PREFIX,
	STALL_COUNTER_KEY,
	VISITOR_COUNTER_KEY,
	STALL_LOCK_PREFIX,
	BATCH_CHUNK_SIZE,
	VALID_SOURCES,
	parse_boolean,
	extract_request_data,
	get_cached_record,
	set_cached_record,
	generate_stall_id,
	generate_visitor_id,
	before_request,
)
from connectfest.services.pricing import (
	get_tier_pricing,
	get_all_tier_pricing as _get_all_tier_pricing,
	DynamicStallPricing,
	STALL_PRICING,
	update_dynamic_pricing as _update_dynamic_pricing,
	admin_create_tier_pricing as _admin_create_tier_pricing,
	admin_update_tier_pricing as _admin_update_tier_pricing,
	admin_delete_tier_pricing as _admin_delete_tier_pricing,
)
from connectfest.services.auth import (
	ensure_frappe_user,
	get_current_user_profile as _get_current_user_profile,
	login_attendee as _login_attendee,
	staff_login as _staff_login,
	user_login as _user_login,
	logout as _logout,
	admin_login as _admin_login,
	admin_create_user as _admin_create_user,
	admin_update_user as _admin_update_user,
	admin_change_user_password as _admin_change_user_password,
	admin_get_roles as _admin_get_roles,
	admin_get_user_access as _admin_get_user_access,
	admin_toggle_user_status as _admin_toggle_user_status,
	admin_get_all_users as _admin_get_all_users,
	admin_get_user_details as _admin_get_user_details,
	admin_delete_user as _admin_delete_user,
	request_contact_update as _request_contact_update,
	verify_and_update_contact as _verify_and_update_contact,
	update_profile as _update_profile,
	admin_grant_scanner_access as _admin_grant_scanner_access,
	admin_get_scanner_users as _admin_get_scanner_users,
	admin_revoke_scanner_access as _admin_revoke_scanner_access,
	admin_toggle_scanner_access as _admin_toggle_scanner_access,
	check_scanner_status as _check_scanner_status,
	admin_grant_referral_access as _admin_grant_referral_access,
)
from connectfest.services.stall_leads import (
	scan_stall_lead as _scan_stall_lead,
	get_my_stall_leads as _get_my_stall_leads,
	get_stall_lead as _get_stall_lead,
	update_stall_lead as _update_stall_lead,
	delete_stall_lead as _delete_stall_lead,
	admin_get_stall_leads as _admin_get_stall_leads,
)
from connectfest.services.stalls import (
	get_stalls as _get_stalls,
	get_stall_detail as _get_stall_detail,
	hold_stall as _hold_stall,
	release_stall_hold as _release_stall_hold,
	admin_set_stall_hold_duration as _admin_set_stall_hold_duration,
	get_stall_hold_settings as _get_stall_hold_settings,
	release_expired_holds as _release_expired_holds,
	toggle_stall_block as _toggle_stall_block,
	get_admin_dashboard_data as _get_admin_dashboard_data,
	admin_get_stalls as _admin_get_stalls,
	admin_create_stall as _admin_create_stall,
	admin_bulk_create_stalls as _admin_bulk_create_stalls,
	admin_get_stall as _admin_get_stall,
	admin_update_stall as _admin_update_stall,
	admin_update_stall_crn as _admin_update_stall_crn,
	update_stall_crn as _update_stall_crn,
	admin_set_stall_crn as _admin_set_stall_crn,
	set_stall_crn as _set_stall_crn,
	toggle_stall_crn as _toggle_stall_crn,
	admin_toggle_stall_crn as _admin_toggle_stall_crn,
	admin_delete_stall as _admin_delete_stall,
	admin_book_stall as _admin_book_stall,
	admin_restore_defaults as _admin_restore_defaults,
	admin_clear_all_bookings as _admin_clear_all_bookings,
	setup_default_stalls as _setup_default_stalls,
	seed_default_stalls as _seed_default_stalls,
)
from connectfest.services.registration import (
	register_stall as _register_stall,
	select_stall as _select_stall,
	register_visitor as _register_visitor,
	check_user_booking_status as _check_user_booking_status,
	upload_visitor_image as _upload_visitor_image,
	admin_get_visitor_registrations as _admin_get_visitor_registrations,
)
from connectfest.services.payments import (
	get_razorpay_config,
	create_razorpay_order as _create_razorpay_order,
	verify_razorpay_payment as _verify_razorpay_payment,
	handle_razorpay_webhook as _handle_razorpay_webhook,
	preview_payment as _preview_payment,
	checkout as _checkout,
	finalize_payment as _finalize_payment,
	admin_confirm_payment as _admin_confirm_payment,
)
from connectfest.services.passes import (
	admin_verify_gate_pass as _admin_verify_gate_pass,
	verify_gate_pass as _verify_gate_pass,
	get_registration as _get_registration,
	get_my_dashboard as _get_my_dashboard,
	get_scanned_users as _get_scanned_users,
	admin_get_scanned_users as _admin_get_scanned_users,
	get_exhibitor_badge as _get_exhibitor_badge,
	update_co_exhibitor_pass as _update_co_exhibitor_pass,
)
from connectfest.services.settings import (
	admin_get_settings as _admin_get_settings,
	admin_update_settings as _admin_update_settings,
	admin_toggle_visitor as _admin_toggle_visitor,
)
from connectfest.services.queue import (
	trigger_async_flush,
	flush_registration_queue,
	get_queue_stats as _get_queue_stats,
	flush_queue as _flush_queue,
)
from connectfest.services.otp import (
	send_otp as _send_otp,
	verify_otp as _verify_otp,
	send_email_otp as _send_email_otp,
	verify_email_otp as _verify_email_otp,
)
from connectfest.services.gallery import (
	get_gallery as _get_gallery,
	get_gallery_item as _get_gallery_item,
	admin_create_gallery_item as _admin_create_gallery_item,
	admin_get_gallery_items as _admin_get_gallery_items,
	admin_update_gallery_item as _admin_update_gallery_item,
	admin_delete_gallery_item as _admin_delete_gallery_item,
	admin_toggle_gallery_pin as _admin_toggle_gallery_pin,
	upload_file as _upload_file,
	admin_upload_gallery_image as _admin_upload_gallery_image,
)
from connectfest.services.sponsors import (
	get_sponsors as _get_sponsors,
	get_sponsor_details as _get_sponsor_details,
	admin_create_sponsor as _admin_create_sponsor,
	admin_get_sponsors as _admin_get_sponsors,
	admin_update_sponsor as _admin_update_sponsor,
	admin_delete_sponsor as _admin_delete_sponsor,
	admin_toggle_sponsor_status as _admin_toggle_sponsor_status,
	setup_default_sponsors as _setup_default_sponsors,
	seed_default_sponsors as _seed_default_sponsors,
	register_sponsor_request as _register_sponsor_request,
	become_a_sponsor as _become_a_sponsor,
	admin_action_sponsor_registration as _admin_action_sponsor_registration,
	admin_accept_sponsor_registration as _admin_accept_sponsor_registration,
	admin_reject_sponsor_registration as _admin_reject_sponsor_registration,
	admin_block_sponsor_registration as _admin_block_sponsor_registration,
	admin_get_sponsor_registrations as _admin_get_sponsor_registrations,
	admin_get_sponsor_registration_details as _admin_get_sponsor_registration_details,
	admin_get_blocked_ips as _admin_get_blocked_ips,
	admin_block_ip as _admin_block_ip,
	admin_unblock_ip as _admin_unblock_ip,
)
from connectfest.services.notifications import (
	send_booking_confirmation_email as _send_booking_confirmation_email,
	send_payment_failure_email as _send_payment_failure_email,
	resend_booking_email as _resend_booking_email,
	send_visitor_confirmation_email as _send_visitor_confirmation_email,
	resend_visitor_email as _resend_visitor_email,
)
from connectfest.services.visitor_badge import (
	download_visitor_badge as _download_visitor_badge,
	get_visitor_badge as _get_visitor_badge,
)
from connectfest.services.exhibitor_badge import (
	download_exhibitor_badge as _download_exhibitor_badge,
	generate_exhibitor_badge_image as _generate_exhibitor_badge_image,
)
from connectfest.services.event_badge import (
	download_event_badge as _download_event_badge,
	generate_event_badge_image as _generate_event_badge_image,
)
from connectfest.services.wati import (
	resend_booking_whatsapp as _resend_booking_whatsapp,
	resend_visitor_whatsapp as _resend_visitor_whatsapp,
	send_booking_confirmation_whatsapp as _send_booking_confirmation_whatsapp,
	send_visitor_registration_whatsapp as _send_visitor_registration_whatsapp,
	test_wati_connection as _test_wati_connection,
)
from connectfest.services.reports import (
	admin_export_bookings_csv as _admin_export_bookings_csv,
	admin_export_bookings_excel as _admin_export_bookings_excel,
	admin_export_bookings_pdf as _admin_export_bookings_pdf,
	admin_get_bookings_report as _admin_get_bookings_report,
	admin_export as _admin_export,
	download_stall_allocation_letter as _download_stall_allocation_letter,
)
from connectfest.services.terms import (
	get_terms_and_conditions as _get_terms_and_conditions,
	get_terms_by_type as _get_terms_by_type,
	admin_get_terms_and_conditions as _admin_get_terms_and_conditions,
	admin_get_terms_item as _admin_get_terms_item,
	admin_create_terms_and_conditions as _admin_create_terms_and_conditions,
	admin_update_terms_and_conditions as _admin_update_terms_and_conditions,
	admin_delete_terms_and_conditions as _admin_delete_terms_and_conditions,
	setup_default_terms as _setup_default_terms,
	seed_default_terms as _seed_default_terms,
)
from connectfest.services.bni_members import (
	admin_create_bni_member as _admin_create_bni_member,
	create_bni_member as _create_bni_member,
	admin_bulk_create_bni_members as _admin_bulk_create_bni_members,
	bulk_create_bni_members as _bulk_create_bni_members,
	admin_get_bni_members as _admin_get_bni_members,
	get_bni_members as _get_bni_members,
	admin_get_bni_member as _admin_get_bni_member,
	get_bni_member as _get_bni_member,
	admin_update_bni_member as _admin_update_bni_member,
	update_bni_member as _update_bni_member,
	admin_edit_bni_member as _admin_edit_bni_member,
	edit_bni_member as _edit_bni_member,
	admin_delete_bni_member as _admin_delete_bni_member,
	delete_bni_member as _delete_bni_member,
	admin_bulk_delete_bni_members as _admin_bulk_delete_bni_members,
	bulk_delete_bni_members as _bulk_delete_bni_members,
	admin_toggle_crn_bni_restriction as _admin_toggle_crn_bni_restriction,
	toggle_crn_bni_restriction as _toggle_crn_bni_restriction,
	admin_set_non_bni_extra_percentage as _admin_set_non_bni_extra_percentage,
	get_non_bni_extra_percentage_info as _get_non_bni_extra_percentage_info,
)
from connectfest.services.referrals import (
	generate_referral_code as _generate_referral_code,
	get_referral_codes as _get_referral_codes,
	get_referral_bookings as _get_referral_bookings,
	update_referral_code as _update_referral_code,
	admin_delete_referral_code as _admin_delete_referral_code,
	validate_referral_code as _validate_referral_code,
	apply_referral_code as _apply_referral_code,
)



# ==============================================================================
# 1. REGISTRATION APIS
# ==============================================================================
@frappe.whitelist(allow_guest=True)
def register_stall(**kwargs):
	"""Exhibitor Registration (Name, Company, Location, Bill, GST, Address, BNI, Contact details)."""
	return _register_stall(**kwargs)


@frappe.whitelist(allow_guest=True)
def register(**kwargs):
	"""Default registration alias pointing to register_stall."""
	return _register_stall(**kwargs)


@frappe.whitelist(allow_guest=True)
def select_stall(registration_id=None, stall_number=None, **kwargs):
	"""Select or change stall for a registered exhibitor before payment."""
	return _select_stall(registration_id=registration_id, stall_number=stall_number, **kwargs)


@frappe.whitelist(allow_guest=True)
def register_visitor(**kwargs):
	"""Visitor Free Registration (Name, Email, Mobile, Area of Interest -> QR Pass)."""
	return _register_visitor(**kwargs)


@frappe.whitelist(allow_guest=True)
def check_user_booking_status(email=None, mobile_no=None, **kwargs):
	"""Check if an email or mobile has existing stall or visitor booking."""
	return _check_user_booking_status(email=email, mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def upload_visitor_image(**kwargs):
	"""Public API: Upload visitor profile photo / image file or base64 to get public /files/... URL."""
	return _upload_visitor_image(**kwargs)


@frappe.whitelist(allow_guest=True)
def upload_image(**kwargs):
	"""Public API: Upload any image file or base64 to get public /files/... URL."""
	return _upload_visitor_image(**kwargs)


@frappe.whitelist(allow_guest=True)
def cleanup_loadtest_data(secret_key=None, **kwargs):
	"""
	Secure cleanup endpoint for load test dummy data (@loadtest.connectfest.local and STALL-TEST-%).
	Strictly restricted to authenticated Super Admins.
	"""
	from connectfest.services.auth import check_admin_permission
	err = check_admin_permission("cleanup test data", **kwargs)
	if err:
		return err

	pattern = "%@loadtest.connectfest.local"
	stall_pattern = "STALL-TEST-%"

	frappe.db.sql("DELETE FROM `tabConnectFest Registration` WHERE email LIKE %s", (pattern,))
	frappe.db.sql("DELETE FROM `tabConnectFest Visitor Registration` WHERE email LIKE %s", (pattern,))

	users = frappe.db.sql("SELECT email FROM `tabUser` WHERE email LIKE %s", (pattern,), as_dict=True)
	if users:
		u_emails = [u["email"] for u in users]
		format_strings = ','.join(['%s'] * len(u_emails))
		frappe.db.sql(f"DELETE FROM `tabHas Role` WHERE parent IN ({format_strings})", tuple(u_emails))
	frappe.db.sql("DELETE FROM `tabUser` WHERE email LIKE %s", (pattern,))
	frappe.db.sql("DELETE FROM `tabConnectFest Stall` WHERE stall_number LIKE %s", (stall_pattern,))

	frappe.db.commit()
	return {
		"status": "success",
		"message": "All test registrations, test users, and test stalls cleaned successfully without disturbing existing data!"
	}


# ==============================================================================
# 2. PAYMENT & NUQID CHECKOUT APIS
# ==============================================================================
@frappe.whitelist(allow_guest=True)
def create_razorpay_order(registration_id=None, stall_number=None, stall_category=None, **kwargs):
	"""Creates Razorpay order. stall_number is STRICTLY MANDATORY at payment."""
	return _create_razorpay_order(registration_id=registration_id, stall_number=stall_number, stall_category=stall_category, **kwargs)


@frappe.whitelist(allow_guest=True)
def preview_payment(**kwargs):
	"""Previews pricing, tier, dimensions for the chosen stall."""
	return _preview_payment(**kwargs)


@frappe.whitelist(allow_guest=True)
def checkout(**kwargs):
	"""Initiates Razorpay checkout popup payload."""
	return _checkout(**kwargs)


@frappe.whitelist(allow_guest=True)
def finalize_payment(**kwargs):
	"""Verifies Razorpay HMAC signature and confirms stall booking."""
	return _finalize_payment(**kwargs)


@frappe.whitelist(allow_guest=True)
def verify_razorpay_payment(**kwargs):
	"""Signature verification core for attendee online payments."""
	return _verify_razorpay_payment(**kwargs)


@frappe.whitelist(allow_guest=True)
def razorpay_webhook(**kwargs):
	"""Public Webhook endpoint for Razorpay payment and order events."""
	return _handle_razorpay_webhook(**kwargs)


@frappe.whitelist(allow_guest=True)
def handle_razorpay_webhook(**kwargs):
	"""Alias for razorpay_webhook."""
	return _handle_razorpay_webhook(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_confirm_payment(**kwargs):
	"""Admin API: Confirm payment directly (Cash or Online) and allocate stall for exhibitor."""
	return _admin_confirm_payment(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_record_cash_payment(**kwargs):
	"""Alias for admin_confirm_payment with default Cash mode."""
	kwargs["payment_mode"] = kwargs.get("payment_mode") or "Cash"
	return _admin_confirm_payment(**kwargs)


# ==============================================================================
# 3. STALL INVENTORY & THEATRE LOCKING APIS
# ==============================================================================
def _set_public_cache_headers(max_age=30, swr=120):
	"""Sets browser/CDN HTTP Cache-Control headers on public read-only API responses."""
	try:
		if hasattr(frappe.local, "response_headers"):
			frappe.local.response_headers["Cache-Control"] = (
				f"public, max-age={int(max_age)}, stale-while-revalidate={int(swr)}"
			)
	except Exception:
		pass


@frappe.whitelist(allow_guest=True)
def get_stalls(**kwargs):
	"""Returns all 220 stalls with live booking status, blueprint coordinates, and zones."""
	_set_public_cache_headers(max_age=3, swr=10)
	return _get_stalls(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_stall_detail(stall_number=None, **kwargs):
	"""Returns public details for a specific stall."""
	return _get_stall_detail(stall_number=stall_number, **kwargs)


@frappe.whitelist(allow_guest=True)
def hold_stall(stall_number=None, **kwargs):
	"""Locks stall in Redis for 10 minutes during checkout."""
	return _hold_stall(stall_number=stall_number, **kwargs)


@frappe.whitelist(allow_guest=True)
def release_stall_hold(stall_number=None, hold_token=None, **kwargs):
	"""Releases temporary stall hold."""
	return _release_stall_hold(stall_number=stall_number, hold_token=hold_token, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_set_stall_hold_duration(duration_minutes=None, **kwargs):
	"""Admin API: Update dynamic stall hold duration in minutes."""
	return _admin_set_stall_hold_duration(duration_minutes=duration_minutes, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_stall_hold_settings(**kwargs):
	"""Public API: Get current stall hold duration settings."""
	return _get_stall_hold_settings(**kwargs)


@frappe.whitelist(allow_guest=True)
def release_expired_holds(**kwargs):
	"""Releases all expired 10-minute stall holds across the system."""
	return _release_expired_holds()


@frappe.whitelist(allow_guest=True)
def toggle_stall_block(stall_number=None, action=None, reason=None, force=0, **kwargs):
	"""Admin API to block/unblock stalls."""
	return _toggle_stall_block(stall_number=stall_number, action=action, reason=reason, force=force, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_admin_dashboard_data(**kwargs):
	"""Real-time dashboard metrics and inventory overview."""
	return _get_admin_dashboard_data(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_live_stall_updates(limit=50, since=None, **kwargs):
	"""Real-time stall updates and active holds for live frontend map synchronization."""
	from connectfest.services.realtime import get_live_stall_updates as _get_live_stall_updates
	return _get_live_stall_updates(limit=limit, since=since)


# ==============================================================================
# 4. PASSES & DASHBOARD APIS
# ==============================================================================
@frappe.whitelist(allow_guest=True)
def admin_verify_gate_pass(pass_code=None, day=None, **kwargs):
	"""Admin Gate Entry QR scanner validation with day verification and duplicate prevention."""
	return _admin_verify_gate_pass(pass_code=pass_code, day=day, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_verify_gate_passs(pass_code=None, day=None, **kwargs):
	"""Typo-tolerant alias for admin_verify_gate_pass."""
	return _admin_verify_gate_pass(pass_code=pass_code, day=day, **kwargs)


@frappe.whitelist(allow_guest=True)
def verify_gate_pass(pass_code=None, day=None, **kwargs):
	"""Gate entry QR scanner validation alias pointing to admin_verify_gate_pass."""
	return _admin_verify_gate_pass(pass_code=pass_code, day=day, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_verify_pass(pass_code=None, day=None, **kwargs):
	"""Admin Verify Pass alias."""
	return _admin_verify_gate_pass(pass_code=pass_code, day=day, **kwargs)


@frappe.whitelist(allow_guest=True)
def verify_pass(pass_code=None, day=None, **kwargs):
	"""Verify Pass alias."""
	return _admin_verify_gate_pass(pass_code=pass_code, day=day, **kwargs)


@frappe.whitelist(allow_guest=True)
def Verify_Pass(pass_code=None, day=None, **kwargs):
	"""Verify_Pass alias matching Hoppscotch collection."""
	return _admin_verify_gate_pass(pass_code=pass_code, day=day, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_scanned_users(status=None, pass_type=None, search=None, scanned_by=None, page=1, limit=50, **kwargs):
	"""
	GET / POST: View scanned attendees (checked-in) and not-scanned attendees (pending).
	Restricted strictly to Administrators and users with the dedicated 'ConnectFest Gate Scanner' role.
	"""
	return _get_scanned_users(status=status, pass_type=pass_type, search=search, scanned_by=scanned_by, page=page, limit=limit, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_scanned_users(status=None, pass_type=None, search=None, scanned_by=None, page=1, limit=50, **kwargs):
	"""Admin alias for get_scanned_users."""
	return _admin_get_scanned_users(status=status, pass_type=pass_type, search=search, scanned_by=scanned_by, page=page, limit=limit, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_check_in_list(**kwargs):
	"""Alias for get_scanned_users."""
	return _get_scanned_users(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_registration(registration_id):
	"""Universal lookup by Registration ID."""
	return _get_registration(registration_id)


@frappe.whitelist(allow_guest=True)
def get_my_dashboard(email=None, mobile_no=None, **kwargs):
	"""Attendee dashboard alias returning complete user profile and bookings."""
	return _get_my_dashboard(email=email, mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_exhibitor_badge(registration_id=None, stall_number=None, **kwargs):
	"""Returns verified Exhibitor Badge details, pass_code and entry QR payload."""
	return _get_exhibitor_badge(registration_id=registration_id, stall_number=stall_number, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_exhibitor_pass(registration_id=None, stall_number=None, **kwargs):
	"""Alias for get_exhibitor_badge."""
	return _get_exhibitor_badge(registration_id=registration_id, stall_number=stall_number, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_badge(registration_id=None, stall_number=None, **kwargs):
	"""General alias for get_exhibitor_badge."""
	return _get_exhibitor_badge(registration_id=registration_id, stall_number=stall_number, **kwargs)


@frappe.whitelist(allow_guest=True)
def update_co_exhibitor_pass(registration_id=None, stall_number=None, name=None, full_name=None, image=None, photo=None, mobile_no=None, email=None, **kwargs):
	"""Assigns or updates the 2nd Exhibitor Pass (Friend / Booth Staff) details."""
	return _update_co_exhibitor_pass(registration_id=registration_id, stall_number=stall_number, name=name, full_name=full_name, image=image, photo=photo, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def update_second_exhibitor_pass(registration_id=None, stall_number=None, name=None, full_name=None, image=None, photo=None, mobile_no=None, email=None, **kwargs):
	"""Alias for update_co_exhibitor_pass."""
	return _update_co_exhibitor_pass(registration_id=registration_id, stall_number=stall_number, name=name, full_name=full_name, image=image, photo=photo, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def set_second_exhibitor_pass(registration_id=None, stall_number=None, name=None, full_name=None, image=None, photo=None, mobile_no=None, email=None, **kwargs):
	"""Alias for update_co_exhibitor_pass."""
	return _update_co_exhibitor_pass(registration_id=registration_id, stall_number=stall_number, name=name, full_name=full_name, image=image, photo=photo, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_current_user_profile(**kwargs):
	"""Resolves logged-in user profile from Frappe session or token."""
	return _get_current_user_profile(**kwargs)


@frappe.whitelist(allow_guest=True)
def me(**kwargs):
	"""Alias for get_current_user_profile."""
	return _get_current_user_profile(**kwargs)


@frappe.whitelist(allow_guest=True)
def login_attendee(email=None, mobile_no=None, password=None, **kwargs):
	"""Attendee login endpoint by email or mobile number."""
	return _login_attendee(email=email, mobile_no=mobile_no, password=password, **kwargs)


@frappe.whitelist(allow_guest=True)
def send_otp(mobile_no=None, **kwargs):
	"""Generates and sends 6-digit OTP to mobile number (or email if mobile_no not passed)."""
	data = kwargs.get("data") or kwargs
	if not mobile_no and (kwargs.get("email") or (isinstance(data, dict) and data.get("email"))):
		return _send_email_otp(**kwargs)
	return _send_otp(mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def verify_otp(mobile_no=None, otp=None, **kwargs):
	"""Verifies OTP for mobile or email."""
	data = kwargs.get("data") or kwargs
	if not mobile_no and (kwargs.get("email") or (isinstance(data, dict) and data.get("email"))):
		return _verify_email_otp(otp=otp, **kwargs)
	return _verify_otp(mobile_no=mobile_no, otp=otp, **kwargs)


@frappe.whitelist(allow_guest=True)
def send_email_otp(email=None, **kwargs):
	"""Generates and sends 6-digit verification OTP to attendee's email."""
	return _send_email_otp(email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def verify_email_otp(email=None, otp=None, **kwargs):
	"""Verifies email OTP and marks email as verified."""
	return _verify_email_otp(email=email, otp=otp, **kwargs)


@frappe.whitelist(allow_guest=True)
def logout(**kwargs):
	"""Logs out the current session user and clears authentication cookies."""
	return _logout(**kwargs)


@frappe.whitelist(allow_guest=True)
def logout_attendee(**kwargs):
	"""Alias for logout: revokes active token and clears session."""
	return _logout(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_login(email=None, password=None, otp=None, **kwargs):
	"""Dedicated Admin Login with Two-Factor Authentication (Password + 2FA OTP)."""
	return _admin_login(email=email, password=password, otp=otp, **kwargs)


@frappe.whitelist(allow_guest=True)
def staff_login(email=None, password=None, **kwargs):
	"""Password-based login for Admin-created Staff, Module Admins, and Pass Scanners."""
	return _staff_login(email=email, password=password, **kwargs)


@frappe.whitelist(allow_guest=True)
def user_login(email=None, password=None, **kwargs):
	"""Alias for staff_login."""
	return _user_login(email=email, password=password, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_create_user(email=None, password=None, mobile_no=None, full_name=None, roles=None, **kwargs):
	"""Admin API: Create Staff / Module Admin / Scanner user with mandatory email+password & optional mobile."""
	return _admin_create_user(email=email, password=password, mobile_no=mobile_no, full_name=full_name, roles=roles, **kwargs)


@frappe.whitelist(allow_guest=True)
def create_user(**kwargs):
	"""Alias for admin_create_user."""
	return _admin_create_user(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_create_staff_user(**kwargs):
	"""Alias for admin_create_user."""
	return _admin_create_user(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_update_user(email=None, user_email=None, password=None, mobile_no=None, full_name=None, roles=None, enabled=None, **kwargs):
	"""Admin API: Update existing user's roles, optional mobile_no, password, or active status."""
	return _admin_update_user(
		email=email, user_email=user_email, password=password,
		mobile_no=mobile_no, full_name=full_name, roles=roles, enabled=enabled, **kwargs
	)


@frappe.whitelist(allow_guest=True)
def update_user(**kwargs):
	"""Alias for admin_update_user."""
	return _admin_update_user(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_update_user_roles(**kwargs):
	"""Alias for admin_update_user focused on role assignment."""
	return _admin_update_user(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_assign_user_roles(**kwargs):
	"""Alias for admin_update_user focused on role assignment."""
	return _admin_update_user(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_roles(**kwargs):
	"""Admin API: Returns all selectable scanner and module CRUD roles for user management UI."""
	return _admin_get_roles(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_available_roles(**kwargs):
	"""Alias for admin_get_roles."""
	return _admin_get_roles(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_change_user_password(email=None, user_email=None, new_password=None, **kwargs):
	"""Admin API: Change a user's password. Revokes all existing sessions."""
	return _admin_change_user_password(email=email, user_email=user_email, new_password=new_password, **kwargs)


@frappe.whitelist(allow_guest=True)
def change_user_password(**kwargs):
	"""Alias for admin_change_user_password."""
	return _admin_change_user_password(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_user_access(email=None, **kwargs):
	"""Admin API: Returns full RBAC permission summary for a user. Omit email to list all staff users."""
	return _admin_get_user_access(email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_user_access(**kwargs):
	"""Alias for admin_get_user_access."""
	return _admin_get_user_access(**kwargs)


@frappe.whitelist(allow_guest=True)
def who_has_access(**kwargs):
	"""Alias for admin_get_user_access."""
	return _admin_get_user_access(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_toggle_user_status(user_email=None, mobile_no=None, enabled=None, **kwargs):
	"""Admin API to enable or disable attendee User accounts."""
	return _admin_toggle_user_status(user_email=user_email, mobile_no=mobile_no, enabled=enabled, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_all_users(**kwargs):
	"""Admin API: Returns a unified directory of all attendees, exhibitors, visitors, and admins."""
	return _admin_get_all_users(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_all_users(**kwargs):
	"""Alias for admin_get_all_users."""
	return _admin_get_all_users(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_user_details(user_email=None, mobile_no=None, **kwargs):
	"""Admin API: Returns complete details of a specific user by email or mobile number."""
	return _admin_get_user_details(user_email=user_email, mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_delete_user(**kwargs):
	"""Admin API: Cascade-deletes user account and releases all their registrations and booked stalls."""
	return _admin_delete_user(**kwargs)


@frappe.whitelist(allow_guest=True)
def delete_user(**kwargs):
	"""Alias for admin_delete_user."""
	return _admin_delete_user(**kwargs)


@frappe.whitelist(allow_guest=True)
def request_contact_update(new_mobile_no=None, new_email=None, **kwargs):
	"""Initiates phone number or email address update with 2-minute OTP verification."""
	return _request_contact_update(new_mobile_no=new_mobile_no, new_email=new_email, **kwargs)


@frappe.whitelist(allow_guest=True)
def verify_and_update_contact(otp=None, **kwargs):
	"""Verifies OTP and updates mobile number and/or email in Frappe User and Registration records."""
	return _verify_and_update_contact(otp=otp, **kwargs)


@frappe.whitelist(allow_guest=True)
def update_profile(**kwargs):
	"""Updates attendee profile details (name, company, logo, location, bill, gst, industry, segment, etc.) for the logged-in user."""
	return _update_profile(**kwargs)


@frappe.whitelist(allow_guest=True)
def edit_profile(**kwargs):
	"""Optimized Edit Profile API: Updates attendee profile details for the logged-in user (alias for update_profile)."""
	return _update_profile(**kwargs)


# ==============================================================================
# 5. ADMIN PRICING & QUEUE APIS
# ==============================================================================
@frappe.whitelist(allow_guest=True)
def get_tier_pricing(**kwargs):
	"""Public API: Returns all active pricing tiers with GST details."""
	_set_public_cache_headers(max_age=60, swr=300)
	return _get_all_tier_pricing(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_all_tier_pricing(**kwargs):
	"""Returns all active pricing tiers with Base Price, GST %, GST Amount, Total, and Plan Description."""
	_set_public_cache_headers(max_age=60, swr=300)
	return _get_all_tier_pricing(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_create_tier_pricing(tier_name=None, price=None, gst_percent=18.0, description=None, **kwargs):
	"""Admin API: Create a new dynamic pricing tier / plan with GST and description."""
	return _admin_create_tier_pricing(tier_name=tier_name, price=price, gst_percent=gst_percent, description=description, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_update_tier_pricing(tier_name=None, price=None, gst_percent=None, description=None, is_active=None, **kwargs):
	"""Admin API: Update an existing tier's price, GST percentage, description, or active status."""
	return _admin_update_tier_pricing(tier_name=tier_name, price=price, gst_percent=gst_percent, description=description, is_active=is_active, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_delete_tier_pricing(tier_name=None, **kwargs):
	"""Admin API: Delete a pricing tier. Prevented if stalls are already booked!"""
	return _admin_delete_tier_pricing(tier_name=tier_name, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_stalls(status=None, tier=None, search=None, page=1, limit=50, **kwargs):
	"""Admin Stall Inventory & Buyer Report API: Status filter, buyer info for booked stalls, and blocked stalls."""
	return _admin_get_stalls(status=status, tier=tier, search=search, page=page, limit=limit, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_create_stall(stall_number=None, tier=None, dimensions=None, price=None, zone=None, **kwargs):
	"""Admin API: Create a new exhibition stall or multiple stalls dynamically."""
	return _admin_create_stall(stall_number=stall_number, tier=tier, dimensions=dimensions, price=price, zone=zone, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_bulk_create_stalls(**kwargs):
	"""Admin API: Bulk Create Multiple Exhibition Stalls dynamically."""
	return _admin_bulk_create_stalls(**kwargs)


@frappe.whitelist(allow_guest=True)
def bulk_create_stalls(**kwargs):
	"""Alias for admin_bulk_create_stalls."""
	return _admin_bulk_create_stalls(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_stall(stall_number=None, **kwargs):
	"""Admin API: Get specific stall details with buyer info and hold status."""
	return _admin_get_stall(stall_number=stall_number, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_update_stall(stall_number=None, **kwargs):
	"""Admin API: Update stall properties (tier, dimensions, price, status, block/unblock)."""
	return _admin_update_stall(stall_number=stall_number, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_update_stall_crn(stall_number=None, crn=None, stall_numbers=None, **kwargs):
	"""Admin API: Set/update CRN (Corner Stall flag: 0 or 1) for a stall or multiple stalls."""
	return _admin_update_stall_crn(stall_number=stall_number, crn=crn, stall_numbers=stall_numbers, **kwargs)


@frappe.whitelist(allow_guest=True)
def update_stall_crn(stall_number=None, crn=None, stall_numbers=None, **kwargs):
	"""Alias for admin_update_stall_crn."""
	return _admin_update_stall_crn(stall_number=stall_number, crn=crn, stall_numbers=stall_numbers, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_set_stall_crn(stall_number=None, crn=None, stall_numbers=None, **kwargs):
	"""Alias for admin_update_stall_crn."""
	return _admin_update_stall_crn(stall_number=stall_number, crn=crn, stall_numbers=stall_numbers, **kwargs)


@frappe.whitelist(allow_guest=True)
def set_stall_crn(stall_number=None, crn=None, stall_numbers=None, **kwargs):
	"""Alias for admin_update_stall_crn."""
	return _admin_update_stall_crn(stall_number=stall_number, crn=crn, stall_numbers=stall_numbers, **kwargs)


@frappe.whitelist(allow_guest=True)
def toggle_stall_crn(stall_number=None, crn=None, stall_numbers=None, **kwargs):
	"""Alias for admin_update_stall_crn."""
	return _admin_update_stall_crn(stall_number=stall_number, crn=crn, stall_numbers=stall_numbers, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_toggle_stall_crn(stall_number=None, crn=None, stall_numbers=None, **kwargs):
	"""Alias for admin_update_stall_crn."""
	return _admin_update_stall_crn(stall_number=stall_number, crn=crn, stall_numbers=stall_numbers, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_delete_stall(stall_number=None, **kwargs):
	"""Admin API: Delete a stall. PREVENTED if stall is already booked!"""
	return _admin_delete_stall(stall_number=stall_number, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_book_stall(**kwargs):
	"""Admin API: Book one or multiple stalls directly for an attendee with Online or Cash payment."""
	return _admin_book_stall(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_book_stall_for_user(**kwargs):
	"""Alias for admin_book_stall."""
	return _admin_book_stall(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_restore_defaults(reset_pricing=1, reset_stalls=1, reset_booked=0, **kwargs):
	"""Admin API: Explicitly restore pristine default pricing (5 tiers) and default 220 stalls on-demand."""
	return _admin_restore_defaults(reset_pricing=reset_pricing, reset_stalls=reset_stalls, reset_booked=reset_booked, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_clear_all_bookings(**kwargs):
	"""
	Admin API: Complete wipe and reset for testing.
	Supports delete_all_stalls=1 / stall_delete_all=1 to delete all stalls.
	Does NOT delete BNI Event Registrations by default (clear_events=0).
	"""
	return _admin_clear_all_bookings(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_reset_test_data(**kwargs):
	"""
	Admin API: Reset test data.
	Supports delete_all_stalls=1 / stall_delete_all=1 to delete all stalls.
	Does NOT delete BNI Event Registrations by default (clear_events=0).
	"""
	return _admin_clear_all_bookings(**kwargs)


@frappe.whitelist(allow_guest=True)
def setup_stalls(seed_stalls=False, **kwargs):
	"""Setup API: Verifies pricing tiers and default settings. Stalls preserved unless seed_stalls=True."""
	from frappe.utils import cint
	return _setup_default_stalls(preserve_booked=True, seed_stalls=bool(cint(seed_stalls)))

seed_stalls = setup_stalls


@frappe.whitelist(allow_guest=True)
def update_dynamic_pricing(silver=None, premium=None, standard=None, regular=None, title_sponsor=None, sponsor=None, **kwargs):
	"""Admin dynamic price updates for all 5 tiers."""
	return _update_dynamic_pricing(silver=silver, premium=premium, standard=standard, regular=regular, title_sponsor=title_sponsor, sponsor=sponsor, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_queue_stats():
	"""Queue monitoring stats."""
	return _get_queue_stats()


@frappe.whitelist(allow_guest=True)
def flush_queue():
	"""Manual Redis to MariaDB queue flush."""
	return _flush_queue()


# ==============================================================================
# 9. GALLERY APIS (Public Website & Admin Multiple Images CRUD + Pinning)
# ==============================================================================
@frappe.whitelist(allow_guest=True)
def get_gallery(**kwargs):
	"""Public API: Returns published gallery items with multiple images (Pinned items first)."""
	_set_public_cache_headers(max_age=60, swr=300)
	return _get_gallery(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_gallery_item(gallery_id=None, **kwargs):
	"""Public API: Returns a single gallery item with all its images."""
	_set_public_cache_headers(max_age=60, swr=300)
	return _get_gallery_item(gallery_id=gallery_id, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_create_gallery_item(**kwargs):
	"""Admin API: Create a gallery item with multiple images and optional pinning."""
	return _admin_create_gallery_item(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_gallery_items(**kwargs):
	"""Admin API: List all gallery items (published + draft) with pagination and filters."""
	return _admin_get_gallery_items(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_update_gallery_item(**kwargs):
	"""Admin API: Update a gallery item (title, description, pin status, images)."""
	return _admin_update_gallery_item(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_delete_gallery_item(gallery_id=None, gallery_ids=None, **kwargs):
	"""Admin API: Delete single or multiple gallery items and their images."""
	return _admin_delete_gallery_item(gallery_id=gallery_id, gallery_ids=gallery_ids, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_delete_gallery_items(gallery_ids=None, **kwargs):
	"""Alias for admin_delete_gallery_item supporting bulk deletion."""
	return _admin_delete_gallery_item(gallery_ids=gallery_ids, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_toggle_gallery_pin(gallery_id=None, gallery_ids=None, is_pinned=None, **kwargs):
	"""Admin API: Pin or unpin single or multiple gallery items to highlight at the top of the website."""
	return _admin_toggle_gallery_pin(gallery_id=gallery_id, gallery_ids=gallery_ids, is_pinned=is_pinned, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_pin_gallery_items(gallery_ids=None, is_pinned=None, **kwargs):
	"""Alias for admin_toggle_gallery_pin supporting bulk pinning."""
	return _admin_toggle_gallery_pin(gallery_ids=gallery_ids, is_pinned=is_pinned, **kwargs)


@frappe.whitelist(allow_guest=True)
def upload_file(**kwargs):
	"""Public Universal Upload API: Upload any file/photo (multipart form-data 'file' or base64) to get a public /files/... URL."""
	return _upload_file(**kwargs)


@frappe.whitelist(allow_guest=True)
def upload_gallery_image(**kwargs):
	"""Public API: Upload an image file or base64 data to get a public /files/... URL."""
	return _upload_file(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_upload_gallery_image(**kwargs):
	"""Legacy alias for upload_file."""
	return _upload_file(**kwargs)


# ==============================================================================
# 10. SPONSOR APIS (Public Website Directory & Admin CRUD + Tiers)
# ==============================================================================
@frappe.whitelist(allow_guest=True)
def get_sponsors(**kwargs):
	"""Public API: Returns active sponsors grouped by category/tier, showing what they sponsored."""
	_set_public_cache_headers(max_age=60, swr=300)
	return _get_sponsors(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_sponsor_details(sponsor_id=None, **kwargs):
	"""Public API: Returns single sponsor full profile."""
	_set_public_cache_headers(max_age=60, swr=300)
	return _get_sponsor_details(sponsor_id=sponsor_id, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_create_sponsor(**kwargs):
	"""Admin API: Add a new sponsor and what they sponsored for."""
	return _admin_create_sponsor(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_sponsors(**kwargs):
	"""Admin API: List all sponsors (active and inactive) with summary counts."""
	return _admin_get_sponsors(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_update_sponsor(sponsor_id=None, **kwargs):
	"""Admin API: Update sponsor information."""
	return _admin_update_sponsor(sponsor_id=sponsor_id, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_delete_sponsor(sponsor_id=None, sponsor_ids=None, **kwargs):
	"""Admin API: Delete single or multiple sponsors."""
	return _admin_delete_sponsor(sponsor_id=sponsor_id, sponsor_ids=sponsor_ids, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_delete_sponsors(sponsor_ids=None, **kwargs):
	"""Alias for admin_delete_sponsor supporting bulk deletion."""
	return _admin_delete_sponsor(sponsor_ids=sponsor_ids, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_toggle_sponsor_status(sponsor_id=None, sponsor_ids=None, **kwargs):
	"""Admin API: Toggle active or featured status for sponsors."""
	return _admin_toggle_sponsor_status(sponsor_id=sponsor_id, sponsor_ids=sponsor_ids, **kwargs)


@frappe.whitelist(allow_guest=True)
def setup_default_sponsors():
	"""Sets up default realistic sponsors for ConnectFest 2027."""
	return _setup_default_sponsors()

seed_default_sponsors = setup_default_sponsors


# --- Become a Sponsor & Sponsor Registration Workflow ---
@frappe.whitelist(allow_guest=True)
def register_sponsor_request(**kwargs):
	"""Public API: Form submission to register for Become a Sponsor (with IP block check)."""
	return _register_sponsor_request(**kwargs)


become_a_sponsor = register_sponsor_request


@frappe.whitelist(allow_guest=True)
def admin_action_sponsor_registration(registration_id=None, action=None, **kwargs):
	"""Admin API: Accept, Reject, or Block a sponsor registration application."""
	return _admin_action_sponsor_registration(registration_id=registration_id, action=action, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_accept_sponsor_registration(registration_id=None, **kwargs):
	"""Admin API: Accept sponsor application and create ConnectFest Sponsor record."""
	return _admin_accept_sponsor_registration(registration_id=registration_id, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_reject_sponsor_registration(registration_id=None, **kwargs):
	"""Admin API: Reject sponsor application (does not create sponsor)."""
	return _admin_reject_sponsor_registration(registration_id=registration_id, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_block_sponsor_registration(registration_id=None, **kwargs):
	"""Admin API: Block sponsor application and permanently block client IP."""
	return _admin_block_sponsor_registration(registration_id=registration_id, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_sponsor_registrations(**kwargs):
	"""Admin API: List and filter sponsor registrations with summary counts."""
	return _admin_get_sponsor_registrations(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_sponsor_registration_details(registration_id=None, **kwargs):
	"""Admin API: Get single sponsor registration details."""
	return _admin_get_sponsor_registration_details(registration_id=registration_id, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_blocked_ips(**kwargs):
	"""Admin API: View all blocked IP addresses."""
	return _admin_get_blocked_ips(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_unblock_ip(ip_address=None, **kwargs):
	"""Admin API: Unblock an IP address so it can submit requests again."""
	return _admin_unblock_ip(ip_address=ip_address, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_block_ip(ip_address=None, **kwargs):
	"""Admin API: Manually block an IP address."""
	return _admin_block_ip(ip_address=ip_address, **kwargs)


# ==============================================================================
# 11. NOTIFICATIONS & EMAIL ALERTS APIS
# ==============================================================================
@frappe.whitelist(allow_guest=True)
def resend_booking_email(registration_id=None, email=None, **kwargs):
	"""Public / Attendee API: Resend booking confirmation email with pass & stall details."""
	return _resend_booking_email(registration_id=registration_id, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_resend_booking_email(registration_id=None, email=None, **kwargs):
	"""Admin alias to resend booking confirmation email."""
	return _resend_booking_email(registration_id=registration_id, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def send_visitor_confirmation_email(registration_id=None, email=None, pass_code=None, **kwargs):
	"""Sends visitor gate pass confirmation email with high-res printable PDF badge attachment."""
	return _send_visitor_confirmation_email(registration_id=registration_id, email=email, pass_code=pass_code, **kwargs)


@frappe.whitelist(allow_guest=True)
def resend_visitor_email(registration_id=None, email=None, pass_code=None, **kwargs):
	"""Public / Attendee API: Resend visitor gate pass confirmation email."""
	return _resend_visitor_email(registration_id=registration_id, email=email, pass_code=pass_code, **kwargs)


@frappe.whitelist(allow_guest=True)
def resend_booking_whatsapp(registration_id=None, mobile_no=None, **kwargs):
	"""Public / Attendee API: Resend booking confirmation WhatsApp message via WATI."""
	return _resend_booking_whatsapp(registration_id=registration_id, mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def send_booking_whatsapp(registration_id=None, mobile_no=None, **kwargs):
	"""Alias for resend_booking_whatsapp."""
	return _resend_booking_whatsapp(registration_id=registration_id, mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def resend_visitor_whatsapp(registration_id=None, mobile_no=None, pass_code=None, **kwargs):
	"""Public / Attendee API: Resend visitor pass confirmation WhatsApp message via WATI."""
	return _resend_visitor_whatsapp(registration_id=registration_id, mobile_no=mobile_no, pass_code=pass_code, **kwargs)


@frappe.whitelist(allow_guest=True)
def send_visitor_whatsapp(registration_id=None, mobile_no=None, pass_code=None, **kwargs):
	"""Alias for resend_visitor_whatsapp."""
	return _resend_visitor_whatsapp(registration_id=registration_id, mobile_no=mobile_no, pass_code=pass_code, **kwargs)


@frappe.whitelist(allow_guest=True)
def test_wati_connection():
	"""Testing utility to verify WATI API connection and approved templates."""
	return _test_wati_connection()


# ==============================================================================
# 12. EXPORT & REPORTING APIS (CSV & PDF DOWNLOADS WITH FILTERS)
# ==============================================================================
@frappe.whitelist(allow_guest=True)
def admin_export_bookings_csv(**kwargs):
	"""
	Admin API: Export attendees and stall bookings as CSV file.
	Supports filters: role (all/exhibitor/visitor), status, payment_status, payment_mode (Online/Cash),
	is_bni_member (1/0), tier (Platinum/Diamond/Gold/Silver), search query.
	"""
	return _admin_export_bookings_csv(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_export_bookings_excel(**kwargs):
	"""
	Admin API: Export attendees and stall bookings as Excel (.xlsx) file.
	"""
	return _admin_export_bookings_excel(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_export_bookings_pdf(**kwargs):
	"""
	Admin API: Export attendees and stall bookings as a beautifully styled PDF report.
	Includes event header, summary KPI cards, detailed records table, and timestamp.
	"""
	return _admin_export_bookings_pdf(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_bookings_report(**kwargs):
	"""
	Admin API: Get JSON reporting data with filters and summary analytics for dashboard display.
	"""
	return _admin_get_bookings_report(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_export(**kwargs):
	"""
	Unified Admin Export API:
	Supports format: 'csv', 'pdf', 'excel' (or 'xlsx'), 'json'
	Supports download: 1 or 0
	Supports filters: role, payment_status, payment_mode, is_bni_member, tier, status, search
	"""
	return _admin_export(**kwargs)


@frappe.whitelist(allow_guest=True)
def download_stall_allocation_letter(registration_id=None, mobile_no=None, email=None, **kwargs):
	"""
	Downloads official 3-page Stall Allocation Letter & Sales Invoice (PDF)
	in the official ConnectFest 2027 template format.
	"""
	return _download_stall_allocation_letter(registration_id=registration_id, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def download_sales_invoice(registration_id=None, mobile_no=None, email=None, **kwargs):
	"""Alias for download_stall_allocation_letter."""
	return _download_stall_allocation_letter(registration_id=registration_id, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def download_invoice(registration_id=None, mobile_no=None, email=None, **kwargs):
	"""Alias for download_stall_allocation_letter."""
	return _download_stall_allocation_letter(registration_id=registration_id, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def download_pass_qr(code=None, pass_code=None, registration_id=None, pass_number=1, **kwargs):
	"""
	Downloads the high-resolution Gate Pass QR Code image directly as a PNG attachment.
	Accessible publicly so attendees can download it from emails or dashboard links.
	"""
	from connectfest.services.passes import download_pass_qr as _download_pass_qr
	return _download_pass_qr(code=code, pass_code=pass_code, registration_id=registration_id, pass_number=pass_number, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_pass_qr_image(code=None, pass_code=None, registration_id=None, pass_number=1, **kwargs):
	"""Public API: Serves Gate Pass QR code directly as image/png inline."""
	from connectfest.services.passes import get_pass_qr_image as _get_pass_qr_image
	return _get_pass_qr_image(code=code, pass_code=pass_code, registration_id=registration_id, pass_number=pass_number, **kwargs)


@frappe.whitelist(allow_guest=True)
def download_visitor_badge(pass_code=None, registration_id=None, mobile_no=None, email=None, **kwargs):
	"""
	Downloads the official vertical Visitor Gate Pass Badge Card as a printable PDF.
	Accessible publicly by pass_code, registration_id, mobile_no, or email.
	"""
	return _download_visitor_badge(pass_code=pass_code, registration_id=registration_id, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def download_visitor_pass(pass_code=None, registration_id=None, mobile_no=None, email=None, **kwargs):
	"""Alias for download_visitor_badge."""
	return _download_visitor_badge(pass_code=pass_code, registration_id=registration_id, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_visitor_badge(pass_code=None, registration_id=None, mobile_no=None, email=None, **kwargs):
	"""Public API: Get structured visitor pass badge data with direct QR and PDF download URLs."""
	return _get_visitor_badge(pass_code=pass_code, registration_id=registration_id, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def download_exhibitor_badge(code=None, registration_id=None, stall_number=None, pass_index=1, **kwargs):
	"""
	Downloads the official Exhibitor Pass Badge image (PNG).
	Accessible publicly by code, registration_id, or stall_number.
	"""
	return _download_exhibitor_badge(code=code, registration_id=registration_id, stall_number=stall_number, pass_index=pass_index, **kwargs)


@frappe.whitelist(allow_guest=True)
def download_exhibitor_pass(code=None, registration_id=None, stall_number=None, pass_index=1, **kwargs):
	"""Alias for download_exhibitor_badge."""
	return _download_exhibitor_badge(code=code, registration_id=registration_id, stall_number=stall_number, pass_index=pass_index, **kwargs)


@frappe.whitelist(allow_guest=True)
def download_event_badge(code=None, registration_id=None, mobile_no=None, email=None, **kwargs):
	"""
	Downloads the official BNI / CNR Event Pass Badge card image (PNG).
	Accessible publicly by code, registration_id, mobile_no, or email.
	"""
	return _download_event_badge(code=code, registration_id=registration_id, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def download_event_pass(code=None, registration_id=None, mobile_no=None, email=None, **kwargs):
	"""Alias for download_event_badge."""
	return _download_event_badge(code=code, registration_id=registration_id, mobile_no=mobile_no, email=email, **kwargs)



# ==============================================================================
# 13. TERMS AND CONDITIONS CRUD APIS
# ==============================================================================
@frappe.whitelist(allow_guest=True)
def get_terms_and_conditions(**kwargs):
	"""Public API: Get active terms and conditions, optionally filtered by type or version."""
	return _get_terms_and_conditions(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_terms_by_type(terms_type=None, **kwargs):
	"""Public API: Get latest active terms for a specific type (e.g. Exhibitor or Visitor)."""
	return _get_terms_by_type(terms_type=terms_type, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_terms_and_conditions(**kwargs):
	"""Admin API: List all terms and conditions (active & inactive) with filters and breakdown."""
	return _admin_get_terms_and_conditions(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_terms_item(terms_id=None, **kwargs):
	"""Admin API: Get a single terms and conditions document by ID."""
	return _admin_get_terms_item(terms_id=terms_id, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_create_terms_and_conditions(**kwargs):
	"""Admin API: Create a new terms and conditions document."""
	return _admin_create_terms_and_conditions(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_update_terms_and_conditions(terms_id=None, **kwargs):
	"""Admin API: Update an existing terms and conditions document."""
	return _admin_update_terms_and_conditions(terms_id=terms_id, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_delete_terms_and_conditions(terms_id=None, terms_ids=None, **kwargs):
	"""Admin API: Delete one or multiple terms and conditions documents."""
	return _admin_delete_terms_and_conditions(terms_id=terms_id, terms_ids=terms_ids, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_delete_terms(terms_ids=None, **kwargs):
	"""Alias for admin_delete_terms_and_conditions supporting bulk deletion."""
	return _admin_delete_terms_and_conditions(terms_ids=terms_ids, **kwargs)



@frappe.whitelist(allow_guest=True)
def setup_default_terms():
	"""Sets up default realistic terms and conditions for ConnectFest 2027."""
	return _setup_default_terms()

seed_default_terms = setup_default_terms


# ==============================================================================
# CNR & BNI MEMBERS MANAGEMENT APIS
# ==============================================================================
@frappe.whitelist(allow_guest=True)
def admin_create_cnr_member(**kwargs):
	"""Admin API: Add single or bulk CNR Member phone numbers with names."""
	return _admin_create_bni_member(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_bulk_create_cnr_members(**kwargs):
	"""Admin API: Dedicated endpoint to bulk create CNR members with mobile numbers and names."""
	return _admin_bulk_create_bni_members(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_cnr_members(**kwargs):
	"""Admin API: List all CNR Members with search, pagination, and status filters."""
	return _admin_get_bni_members(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_cnr_member(mobile_no=None, **kwargs):
	"""Admin API: Get single CNR member details by mobile number."""
	return _admin_get_bni_member(mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_update_cnr_member(mobile_no=None, **kwargs):
	"""Admin API: Update CNR member information."""
	return _admin_update_bni_member(mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_delete_cnr_member(mobile_no=None, mobile_numbers=None, select_all=None, delete_all=None, **kwargs):
	"""Admin API: Delete single, multiple, or all CNR member records."""
	return _admin_delete_bni_member(
		mobile_no=mobile_no,
		mobile_numbers=mobile_numbers,
		select_all=select_all,
		delete_all=delete_all,
		**kwargs,
	)


@frappe.whitelist(allow_guest=True)
def admin_bulk_delete_cnr_members(mobile_numbers=None, select_all=None, delete_all=None, **kwargs):
	"""Admin API: Bulk delete CNR members by list of mobile numbers or delete all."""
	return _admin_bulk_delete_bni_members(
		mobile_numbers=mobile_numbers,
		select_all=select_all,
		delete_all=delete_all,
		**kwargs,
	)


@frappe.whitelist(allow_guest=True)
def admin_create_bni_member(**kwargs):
	"""Admin API: Add single or bulk BNI Member phone numbers with names."""
	return _admin_create_bni_member(**kwargs)


@frappe.whitelist(allow_guest=True)
def create_bni_member(**kwargs):
	"""Alias for admin_create_bni_member."""
	return _admin_create_bni_member(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_bulk_create_bni_members(**kwargs):
	"""Admin API: Dedicated endpoint to bulk create BNI members with mobile numbers and names."""
	return _admin_bulk_create_bni_members(**kwargs)


@frappe.whitelist(allow_guest=True)
def bulk_create_bni_members(**kwargs):
	"""Alias for admin_bulk_create_bni_members."""
	return _admin_bulk_create_bni_members(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_bni_members(**kwargs):
	"""Admin API: List all BNI Members with search, pagination, and status filters."""
	return _admin_get_bni_members(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_bni_members(**kwargs):
	"""Alias for admin_get_bni_members."""
	return _admin_get_bni_members(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_bni_member(mobile_no=None, **kwargs):
	"""Admin API: Get single BNI member details by mobile number."""
	return _admin_get_bni_member(mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_bni_member(mobile_no=None, **kwargs):
	"""Alias for admin_get_bni_member."""
	return _admin_get_bni_member(mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_update_bni_member(mobile_no=None, **kwargs):
	"""Admin API: Update BNI member information."""
	return _admin_update_bni_member(mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def update_bni_member(mobile_no=None, **kwargs):
	"""Alias for admin_update_bni_member."""
	return _admin_update_bni_member(mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_edit_bni_member(mobile_no=None, **kwargs):
	"""Alias for admin_update_bni_member."""
	return _admin_update_bni_member(mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def edit_bni_member(mobile_no=None, **kwargs):
	"""Alias for admin_update_bni_member."""
	return _admin_update_bni_member(mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_delete_bni_member(mobile_no=None, mobile_numbers=None, select_all=None, delete_all=None, **kwargs):
	"""Admin API: Delete single, multiple, or all BNI member records."""
	return _admin_delete_bni_member(
		mobile_no=mobile_no,
		mobile_numbers=mobile_numbers,
		select_all=select_all,
		delete_all=delete_all,
		**kwargs,
	)


@frappe.whitelist(allow_guest=True)
def delete_bni_member(mobile_no=None, mobile_numbers=None, select_all=None, delete_all=None, **kwargs):
	"""Alias for admin_delete_bni_member."""
	return _admin_delete_bni_member(
		mobile_no=mobile_no,
		mobile_numbers=mobile_numbers,
		select_all=select_all,
		delete_all=delete_all,
		**kwargs,
	)


@frappe.whitelist(allow_guest=True)
def admin_bulk_delete_bni_members(mobile_numbers=None, select_all=None, delete_all=None, **kwargs):
	"""Admin API: Bulk delete BNI members by list of mobile numbers or delete all."""
	return _admin_bulk_delete_bni_members(
		mobile_numbers=mobile_numbers,
		select_all=select_all,
		delete_all=delete_all,
		**kwargs,
	)


@frappe.whitelist(allow_guest=True)
def bulk_delete_bni_members(mobile_numbers=None, select_all=None, delete_all=None, **kwargs):
	"""Alias for admin_bulk_delete_bni_members."""
	return _admin_bulk_delete_bni_members(
		mobile_numbers=mobile_numbers,
		select_all=select_all,
		delete_all=delete_all,
		**kwargs,
	)


@frappe.whitelist(allow_guest=True)
def admin_toggle_crn_bni_restriction(enable=None, **kwargs):
	"""
	Admin API: Toggle or set CRN BNI restriction (1=ON, 0=OFF) and configure non-BNI member extra percentage surcharge.
	"""
	return _admin_toggle_crn_bni_restriction(enable=enable, **kwargs)


@frappe.whitelist(allow_guest=True)
def toggle_crn_bni_restriction(enable=None, **kwargs):
	"""Alias for admin_toggle_crn_bni_restriction."""
	return _admin_toggle_crn_bni_restriction(enable=enable, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_set_non_bni_extra_percentage(percentage=None, **kwargs):
	"""Admin API: Set the extra percentage surcharge for non-BNI members (e.g. 10 for 10%)."""
	return _admin_set_non_bni_extra_percentage(percentage=percentage, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_non_bni_extra_percentage_info(**kwargs):
	"""Public API: Get current CRN status and non-BNI extra percentage."""
	return _get_non_bni_extra_percentage_info(**kwargs)


# ============================================================================
# ConnectFest BNI Events API (Registration, Email OTP, Pass Check & Verify)
# ============================================================================

from connectfest.services.bni_events import (
	check_bni_event_number as _check_bni_event_number,
	register_bni_event as _register_bni_event,
	verify_bni_event_pass as _verify_bni_event_pass,
	get_bni_event_pass as _get_bni_event_pass,
	admin_get_bni_event_registrations as _admin_get_bni_event_registrations,
	get_bni_event_registrations as _get_bni_event_registrations,
	get_event_registrations as _get_event_registrations,
	admin_get_event_registrations as _admin_get_event_registrations,
	get_bni_event_registration as _get_bni_event_registration,
	get_event_registration as _get_event_registration,
)


@frappe.whitelist(allow_guest=True)
def check_bni_event_number(mobile_no=None, email=None, name=None, full_name=None, **kwargs):
	"""
	Pre-registration check API: Validates Name, Mobile number, and Email against CNR Member database
	and checks if already registered before requesting OTP.
	"""
	return _check_bni_event_number(mobile_no=mobile_no, email=email, name=name or full_name, **kwargs)


@frappe.whitelist(allow_guest=True)
def check_bni_number(mobile_no=None, email=None, name=None, full_name=None, **kwargs):
	"""Alias for check_bni_event_number."""
	return _check_bni_event_number(mobile_no=mobile_no, email=email, name=name or full_name, **kwargs)


@frappe.whitelist(allow_guest=True)
def check_event_number(mobile_no=None, email=None, name=None, full_name=None, **kwargs):
	"""Alias for check_bni_event_number."""
	return _check_bni_event_number(mobile_no=mobile_no, email=email, name=name or full_name, **kwargs)


@frappe.whitelist(allow_guest=True)
def register_bni_event(**kwargs):
	"""
	BNI Events Registration API.
	Mandatory:
	- Mobile number must exist in ConnectFest BNI Member DocType.
	- Email OTP verification is optional during registration (can be sent/verified separately).
	- Generates unique BNI Event Pass Code & QR Payload.
	"""
	return _register_bni_event(**kwargs)


@frappe.whitelist(allow_guest=True)
def register_event(**kwargs):
	"""Event Registration API (Universal alias for register_bni_event)."""
	return _register_bni_event(**kwargs)


@frappe.whitelist(allow_guest=True)
def verify_bni_event_pass(pass_code=None, **kwargs):
	"""
	Gate Verification / Scanner API for BNI Event Passes (same as visitor pass check).
	Accepts pass_code, qr_code, registration_id, or mobile_no.
	"""
	return _verify_bni_event_pass(pass_code=pass_code, **kwargs)


@frappe.whitelist(allow_guest=True)
def check_bni_event_pass(pass_code=None, **kwargs):
	"""Alias for verify_bni_event_pass."""
	return _verify_bni_event_pass(pass_code=pass_code, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_bni_event_pass(pass_code=None, registration_id=None, mobile_no=None, email=None, **kwargs):
	"""Retrieves attendee's digital pass details and QR payload for BNI Events."""
	return _get_bni_event_pass(pass_code=pass_code, registration_id=registration_id, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_event_pass(pass_code=None, registration_id=None, mobile_no=None, email=None, **kwargs):
	"""Alias for get_bni_event_pass."""
	return _get_bni_event_pass(pass_code=pass_code, registration_id=registration_id, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_pass(pass_code=None, registration_id=None, mobile_no=None, email=None, **kwargs):
	"""Universal Alias for get_bni_event_pass."""
	return _get_bni_event_pass(pass_code=pass_code, registration_id=registration_id, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_bni_event_registrations(**kwargs):
	"""Admin API: List, search, filter BNI Event registrations and check-in stats."""
	return _admin_get_bni_event_registrations(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_bni_event_registrations(**kwargs):
	"""GET API: List all BNI Event registered attendees with full payload & check-in counts."""
	return _admin_get_bni_event_registrations(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_event_registrations(**kwargs):
	"""GET API: Alias for get_bni_event_registrations."""
	return _admin_get_bni_event_registrations(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_event_registrations(**kwargs):
	"""Admin GET API: Alias for admin_get_bni_event_registrations."""
	return _admin_get_bni_event_registrations(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_bni_event_registration(registration_id=None, pass_code=None, mobile_no=None, email=None, **kwargs):
	"""GET API: Retrieve details and payload for a single registered BNI event attendee."""
	return _get_bni_event_pass(pass_code=pass_code, registration_id=registration_id, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def get_event_registration(registration_id=None, pass_code=None, mobile_no=None, email=None, **kwargs):
	"""GET API: Alias for get_bni_event_registration."""
	return _get_bni_event_pass(pass_code=pass_code, registration_id=registration_id, mobile_no=mobile_no, email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_visitor_registrations(**kwargs):
	"""Admin & Scanner API: List, search, filter Visitor registrations and check-in stats."""
	return _admin_get_visitor_registrations(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_visitor_registrations(**kwargs):
	"""GET API: List all Visitor registered attendees with full payload & check-in counts."""
	return _admin_get_visitor_registrations(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_visitor_registers(**kwargs):
	"""GET API: Alias for get_visitor_registrations (matches Get Event Registers style)."""
	return _admin_get_visitor_registrations(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_visitors(**kwargs):
	"""GET API: Alias for get_visitor_registrations."""
	return _admin_get_visitor_registrations(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_visitors(**kwargs):
	"""Admin GET API: Alias for admin_get_visitor_registrations."""
	return _admin_get_visitor_registrations(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_visitor_registers(**kwargs):
	"""Admin GET API: Alias for admin_get_visitor_registrations."""
	return _admin_get_visitor_registrations(**kwargs)


# ============================================================================
# Gate Scanner Access Delegation APIs (Admin grants volunteer/guard scan access)
# ============================================================================

@frappe.whitelist(allow_guest=True)
def admin_grant_scanner_access(email=None, user_email=None, mobile_no=None, full_name=None, enable=None, **kwargs):
	"""
	Admin API: Delegate gate pass scanning access to a specific staff/volunteer/user.
	Once granted, they can scan both Visitor passes and BNI Event passes.
	"""
	return _admin_grant_scanner_access(email=email, user_email=user_email, mobile_no=mobile_no, full_name=full_name, enable=enable, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_toggle_scanner_access(user_email=None, mobile_no=None, enable=None, **kwargs):
	"""Alias for admin_grant_scanner_access."""
	return _admin_toggle_scanner_access(user_email=user_email, mobile_no=mobile_no, enable=enable, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_revoke_scanner_access(user_email=None, mobile_no=None, **kwargs):
	"""Admin API: Revoke gate pass scanning access from a user."""
	return _admin_revoke_scanner_access(user_email=user_email, mobile_no=mobile_no, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_scanner_users(**kwargs):
	"""Admin API: List all users who have gate pass scanner privileges and their scan stats."""
	return _admin_get_scanner_users(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_scanner_users(**kwargs):
	"""Alias for admin_get_scanner_users."""
	return _admin_get_scanner_users(**kwargs)


@frappe.whitelist(allow_guest=True)
def check_scanner_status(email=None, **kwargs):
	"""
	Public endpoint to check if an email has Gate Scanner or Administrator privileges.
	Accessible to unauthenticated guests and logged-in users alike.
	"""
	return _check_scanner_status(email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def check_scanner(email=None, **kwargs):
	"""Alias for check_scanner_status."""
	return _check_scanner_status(email=email, **kwargs)


@frappe.whitelist(allow_guest=True)
def is_scanner(email=None, **kwargs):
	"""Alias for check_scanner_status."""
	return _check_scanner_status(email=email, **kwargs)


# ============================================================================
# ConnectFest Settings Admin APIs
# Scope: Stall Tier Pricing, Event Configuration, OTP Expiry (Seconds)
# Strictly restricted to Administrator / System Manager
# ============================================================================

@frappe.whitelist(allow_guest=True)
def admin_get_settings(**kwargs):
	"""
	Admin API (GET): Fetch ConnectFest Settings for:
	- Stall Tier Pricing
	- Event Configuration (excluding dashboard url)
	- OTP Expiry (Seconds) (excluding email verified validity)
	"""
	return _admin_get_settings(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_admin_settings(**kwargs):
	"""Alias for admin_get_settings."""
	return _admin_get_settings(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_update_settings(**kwargs):
	"""
	Admin API (POST): Update ConnectFest Settings for:
	- Stall Tier Pricing
	- Event Configuration (excluding dashboard url)
	- OTP Expiry (Seconds) (excluding email verified validity)
	"""
	return _admin_update_settings(**kwargs)


@frappe.whitelist(allow_guest=True)
def update_admin_settings(**kwargs):
	"""Alias for admin_update_settings."""
	return _admin_update_settings(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_settings(**kwargs):
	"""
	Unified Admin Settings API:
	- Handles GET requests by fetching settings.
	- Handles POST / PUT requests by updating settings.
	"""
	req_method = getattr(frappe.request, "method", "GET").upper() if hasattr(frappe, "request") and frappe.request else "GET"
	if req_method in ["POST", "PUT", "PATCH"]:
		return _admin_update_settings(**kwargs)
	return _admin_get_settings(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_toggle_visitor(visitor_toggle=None, enabled=None, status=None, **kwargs):
	"""Toggle visitor_toggle (1/0) in ConnectFest Settings. Allowed for Administrator and Visitor Scanner."""
	return _admin_toggle_visitor(visitor_toggle=visitor_toggle, enabled=enabled, status=status, **kwargs)


@frappe.whitelist(allow_guest=True)
def toggle_visitor(visitor_toggle=None, enabled=None, status=None, **kwargs):
	"""Alias for admin_toggle_visitor."""
	return _admin_toggle_visitor(visitor_toggle=visitor_toggle, enabled=enabled, status=status, **kwargs)


# ==============================================================================
# REFERRAL CODE & FREE STALL BOOKING APIS
# ==============================================================================
@frappe.whitelist(allow_guest=True)
def generate_referral_code(**kwargs):
	"""Add a custom referral code or auto-generate crypto-random referral code(s). Allowed for Super Admin and users granted referral access."""
	return _generate_referral_code(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_create_referral_code(**kwargs):
	"""Alias for generate_referral_code."""
	return _generate_referral_code(**kwargs)


@frappe.whitelist(allow_guest=True)
def create_referral_code(**kwargs):
	"""Alias for generate_referral_code."""
	return _generate_referral_code(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_referral_codes(**kwargs):
	"""List referral codes (Super Admin sees all; delegated referral users see only codes they created)."""
	return _get_referral_codes(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_referral_codes(**kwargs):
	"""Alias for get_referral_codes."""
	return _get_referral_codes(**kwargs)


@frappe.whitelist(allow_guest=True)
def update_referral_code(**kwargs):
	"""Update remarks (or Active/Disabled status for unused codes) on referral code(s)."""
	return _update_referral_code(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_update_referral_code(**kwargs):
	"""Alias for update_referral_code."""
	return _update_referral_code(**kwargs)


@frappe.whitelist(allow_guest=True)
def edit_referral_code(**kwargs):
	"""Alias for update_referral_code."""
	return _update_referral_code(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_delete_referral_code(**kwargs):
	"""Delete, disable, or enable single or multiple unused referral codes."""
	return _admin_delete_referral_code(**kwargs)


@frappe.whitelist(allow_guest=True)
def delete_referral_code(**kwargs):
	"""Alias for admin_delete_referral_code."""
	return _admin_delete_referral_code(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_bulk_delete_referral_codes(**kwargs):
	"""Bulk delete, disable, or enable multiple unused referral codes."""
	return _admin_delete_referral_code(**kwargs)


@frappe.whitelist(allow_guest=True)
def bulk_delete_referral_codes(**kwargs):
	"""Alias for admin_bulk_delete_referral_codes."""
	return _admin_delete_referral_code(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_referral_bookings(**kwargs):
	"""List all users/exhibitors who booked a stall using a referral code (₹0 Free Referral Payment)."""
	return _get_referral_bookings(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_referral_bookings(**kwargs):
	"""Alias for get_referral_bookings."""
	return _get_referral_bookings(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_referral_users(**kwargs):
	"""Alias for get_referral_bookings."""
	return _get_referral_bookings(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_bulk_delete_users(**kwargs):
	"""Admin API: Bulk delete multiple users and their associated registrations/stalls."""
	return _admin_delete_user(**kwargs)


@frappe.whitelist(allow_guest=True)
def bulk_delete_users(**kwargs):
	"""Alias for admin_bulk_delete_users."""
	return _admin_delete_user(**kwargs)


@frappe.whitelist(allow_guest=True)
def validate_referral_code(**kwargs):
	"""Check whether a referral code is valid and unused for the logged-in user before confirming stall booking."""
	return _validate_referral_code(**kwargs)


@frappe.whitelist(allow_guest=True)
def apply_referral_code(registration_id=None, stall_number=None, referral_code=None, **kwargs):
	"""Redeem a single-use referral code to book a stall for 100% FREE (1 code = 1 stall, 1 user = 1 referral code once)."""
	return _apply_referral_code(registration_id=registration_id, stall_number=stall_number, referral_code=referral_code, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_grant_referral_access(email=None, user_email=None, mobile_no=None, full_name=None, enable=None, **kwargs):
	"""Super Admin API: Grant or revoke referral code generation access (referral_code_generate) for any user."""
	return _admin_grant_referral_access(email=email, user_email=user_email, mobile_no=mobile_no, full_name=full_name, enable=enable, **kwargs)


@frappe.whitelist(allow_guest=True)
def grant_referral_access(email=None, user_email=None, mobile_no=None, full_name=None, enable=None, **kwargs):
	"""Alias for admin_grant_referral_access."""
	return _admin_grant_referral_access(email=email, user_email=user_email, mobile_no=mobile_no, full_name=full_name, enable=enable, **kwargs)


# ==============================================================================
# EXHIBITOR STALL LEAD CAPTURE APIS (QR SCAN + REMARKS CRUD + ADMIN VIEW)
# ==============================================================================
@frappe.whitelist(allow_guest=True)
def scan_stall_lead(**kwargs):
	"""Exhibitor API: Scan a Visitor/Exhibitor QR or Pass Code + add remarks into own stall lead list."""
	return _scan_stall_lead(**kwargs)


@frappe.whitelist(allow_guest=True)
def create_stall_lead(**kwargs):
	"""Alias for scan_stall_lead."""
	return _scan_stall_lead(**kwargs)


@frappe.whitelist(allow_guest=True)
def add_stall_lead(**kwargs):
	"""Alias for scan_stall_lead."""
	return _scan_stall_lead(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_my_stall_leads(**kwargs):
	"""Exhibitor API: List only leads captured by the logged-in exhibitor's own booked stall(s)."""
	return _get_my_stall_leads(**kwargs)


@frappe.whitelist(allow_guest=True)
def my_stall_leads(**kwargs):
	"""Alias for get_my_stall_leads."""
	return _get_my_stall_leads(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_stall_lead(lead_id=None, **kwargs):
	"""Get a single stall lead detail (Lead Owner, Super Admin, or stall_leads RBAC viewer)."""
	return _get_stall_lead(lead_id=lead_id, **kwargs)


@frappe.whitelist(allow_guest=True)
def update_stall_lead(lead_id=None, **kwargs):
	"""Exhibitor API: Update remarks on a captured stall lead."""
	return _update_stall_lead(lead_id=lead_id, **kwargs)


@frappe.whitelist(allow_guest=True)
def edit_stall_lead(lead_id=None, **kwargs):
	"""Alias for update_stall_lead."""
	return _update_stall_lead(lead_id=lead_id, **kwargs)


@frappe.whitelist(allow_guest=True)
def delete_stall_lead(lead_id=None, **kwargs):
	"""Exhibitor API: Delete single or multiple captured stall leads."""
	return _delete_stall_lead(lead_id=lead_id, **kwargs)


@frappe.whitelist(allow_guest=True)
def bulk_delete_stall_leads(lead_id=None, **kwargs):
	"""Alias for delete_stall_lead."""
	return _delete_stall_lead(lead_id=lead_id, **kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_stall_leads(**kwargs):
	"""Admin + 'stall_leads' RBAC Viewer GET API: View all exhibitor-captured leads across all stalls."""
	return _admin_get_stall_leads(**kwargs)


@frappe.whitelist(allow_guest=True)
def admin_get_all_stall_leads(**kwargs):
	"""Alias for admin_get_stall_leads."""
	return _admin_get_stall_leads(**kwargs)


@frappe.whitelist(allow_guest=True)
def get_all_stall_leads(**kwargs):
	"""Alias for admin_get_stall_leads."""
	return _admin_get_stall_leads(**kwargs)







