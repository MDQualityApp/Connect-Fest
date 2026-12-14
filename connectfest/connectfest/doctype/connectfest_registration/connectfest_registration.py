# Copyright (c) 2026, MDQuality Apps and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import cint, flt, cstr

STALL_PRICING = {
	"Regular": 25000.0,
	"Standard": 35000.0,
	"Premium": 45000.0,
	"Silver": 100000.0,
}


class ConnectFestRegistration(Document):
	def before_insert(self):
		if not self.registration_id and self.name:
			self.registration_id = self.name
		self.set_pricing()

	def validate(self):
		# Authoritative dynamic verification against ConnectFest CNR Member
		if self.mobile_no or self.email:
			try:
				from connectfest.services.bni_members import is_valid_bni_member
				is_cnr, cnr_doc = is_valid_bni_member(mobile_no=self.mobile_no, email=self.email, name=self.full_name)
				if is_cnr:
					self.is_cnr_member = 1
					if cnr_doc:
						if not self.chapter_name and cnr_doc.get("chapter_name"):
							self.chapter_name = cnr_doc.get("chapter_name")
						if not self.region_name and cnr_doc.get("region_name"):
							self.region_name = cnr_doc.get("region_name")
				else:
					self.is_cnr_member = 0
			except Exception:
				pass

		# BNI Member Yes/No Validation:
		# If user claims to be a BNI member (Yes), Chapter Name & Region Name are mandatory!
		# If No, they are optional.
		is_bni_yes = cint(self.is_bni_member) == 1
		if is_bni_yes:
			self.is_bni_member = 1
			if not (self.region_name and self.region_name.strip()):
				frappe.throw("Region Name is mandatory when BNI Member is Yes", title="Validation Error")
			if not (self.chapter_name and self.chapter_name.strip()):
				frappe.throw("Chapter Name is mandatory when BNI Member is Yes", title="Validation Error")
		else:
			self.is_bni_member = 0

		# Prevent cross-account conflict, but allow multiple stall bookings for the same user
		if self.email or self.mobile_no:
			existing = frappe.db.sql("""
				SELECT name, registration_id, email, mobile_no, stall_number, payment_status, payment_mode
				FROM `tabConnectFest Registration`
				WHERE (email = %(email)s OR mobile_no = %(mobile)s)
				  AND name != %(name)s
			""", {"email": self.email, "mobile": self.mobile_no, "name": self.name or ""}, as_dict=True)
			if existing:
				for ex in existing:
					ex_email = (ex.get("email") or "").strip().lower()
					ex_mob = (ex.get("mobile_no") or "").strip()
					req_email = (self.email or "").strip().lower()
					req_mob = (self.mobile_no or "").strip()

					# Conflict A: Mobile already used by another email
					if req_mob and ex_mob == req_mob and ex_email != req_email:
						frappe.throw(frappe._("Mobile number is already registered with another account! Each mobile number can only be used once."))

					# Conflict B: Email already used by another mobile
					if req_email and ex_email == req_email and req_mob and ex_mob != req_mob:
						frappe.throw(frappe._("Email address is already registered with a different mobile number! Please use your registered mobile number."))

					# If same stall already booked and paid by this user
					if self.stall_number and ex.get("stall_number") == self.stall_number and ex.get("payment_status") == "Paid":
						frappe.throw(frappe._("Stall '{0}' is already booked and confirmed.").format(self.stall_number))

					# Strict 1-stall-per-user rule for normal users (Admin/Staff can book multiple stalls for a user)
					if self.stall_number and ex.get("stall_number") and ex.get("stall_number") != self.stall_number:
						if ex.get("payment_status") == "Paid" or str(ex.get("payment_mode") or "").lower() == "block":
							sess_u = getattr(frappe.session, "user", None)
							from connectfest.services.auth import is_admin_user, has_module_access
							is_adm_ctx = (
								getattr(getattr(frappe, "flags", None), "_in_admin_stall_booking", False)
								or sess_u == "Administrator"
								or is_admin_user(sess_u)
								or has_module_access(sess_u, "stall")
								or has_module_access(sess_u, "bni_members")
							)
							if not is_adm_ctx:
								frappe.throw(frappe._("One user can only book one stall! You already have stall '{0}'.").format(ex.get("stall_number")))

		if self.payment_mode and self.payment_mode.lower() in ("cash", "cheque", "bank transfer"):
			sess_user = getattr(frappe.session, "user", None)
			from connectfest.services.auth import is_admin_user, has_module_access
			if sess_user and sess_user != "Administrator" and not is_admin_user(sess_user) and not has_module_access(sess_user, "stall"):
				frappe.throw(frappe._("Cash payments can only be processed and recorded by Event Administration at the venue desk. Exhibitors must pay online via Razorpay."))

		if self.payment_status == "Paid":
			if not self.stall_number:
				frappe.throw(frappe._("Stall Number (stall_number) is mandatory to confirm payment! Please select a valid stall."))

		if self.stall_number:
			if not frappe.db.exists("ConnectFest Stall", self.stall_number):
				frappe.throw(frappe._("Stall '{0}' does not exist in ConnectFest inventory").format(self.stall_number))

			stall = frappe.get_doc("ConnectFest Stall", self.stall_number)
			sess_u = getattr(frappe.session, "user", None)
			from connectfest.services.auth import is_admin_user, has_module_access
			if stall.is_blocked_by_admin and not is_admin_user(sess_u) and not has_module_access(sess_u, "stall"):
				frappe.throw(frappe._("Stall '{0}' is blocked by administration ({1})").format(self.stall_number, stall.blocked_reason or "Reserved"))

			if stall.status == "Booked" and stall.booked_by_registration and stall.booked_by_registration != (self.registration_id or self.name):
				frappe.throw(frappe._("Stall '{0}' is already booked and confirmed by another exhibitor.").format(self.stall_number))

		self.set_pricing()

		if self.is_bni_member:
			for field in ["region_name", "chapter_name"]:
				if not self.get(field):
					self.set(field, "BNI")

		if self.email:
			from connectfest.services.auth import ensure_frappe_user
			ensure_frappe_user(self.email, self.full_name, self.mobile_no, role="Website User")

		# Auto-generate or Regenerate Exhibitor Pass Badge Image if stall is booked and payment is Paid
		if self.stall_number and self.payment_status == "Paid":
			doc_before = self.get_doc_before_save()
			needs_regen_p1 = (
				not getattr(self, "exhibitor_pass_url", None)
				or not doc_before
				or doc_before.full_name != self.full_name
				or doc_before.company_name != self.company_name
				or doc_before.company_logo != self.company_logo
				or getattr(doc_before, "pass_1_image", None) != getattr(self, "pass_1_image", None)
				or doc_before.stall_number != self.stall_number
				or getattr(doc_before, "is_cnr_member", None) != getattr(self, "is_cnr_member", None)
			)
			if needs_regen_p1:
				try:
					from connectfest.services.exhibitor_badge import generate_exhibitor_badge_image
					b_url = generate_exhibitor_badge_image(self, pass_index=1)
					if b_url:
						self.exhibitor_pass_url = b_url
				except Exception:
					pass

			if getattr(self, "pass_2_name", None):
				needs_regen_p2 = (
					not getattr(self, "pass_2_pass_url", None)
					or not doc_before
					or getattr(doc_before, "pass_2_name", None) != self.pass_2_name
					or getattr(doc_before, "pass_2_image", None) != getattr(self, "pass_2_image", None)
					or doc_before.stall_number != self.stall_number
				)
				if needs_regen_p2:
					try:
						from connectfest.services.exhibitor_badge import generate_exhibitor_badge_image
						b2_url = generate_exhibitor_badge_image(self, pass_index=2)
						if b2_url:
							self.pass_2_pass_url = b2_url
					except Exception:
						pass

	def before_save(self):
		try:
			from connectfest.services.common import compute_registration_hmac
			if hasattr(self, "integrity_hmac") or frappe.db.has_column("ConnectFest Registration", "integrity_hmac"):
				self.integrity_hmac = compute_registration_hmac(
					self.registration_id or self.name,
					self.stall_number,
					self.email,
					self.mobile_no,
					self.payment_status,
					self.amount,
				)
		except Exception:
			pass

	def set_pricing(self):
		# Free Referral Booking Rule: If booked via Referral, amount is strictly locked at 0.0!
		if str(getattr(self, "payment_mode", "") or "").strip().lower() == "referral":
			self.amount = 0.0
			return

		# Immutability Rule: If payment is already Confirmed/Paid, the transaction amount is strictly locked!
		# Admin price changes or surcharge updates must NEVER retroactively alter paid bookings!
		if self.payment_status == "Paid" and flt(self.amount) > 0:
			return

		# If amount has already been calculated (e.g. with dynamic non-CNR surcharge) and stall hasn't changed, preserve it!
		doc_before = self.get_doc_before_save()
		if doc_before and doc_before.stall_number == self.stall_number and flt(self.amount) > 0:
			return

		if self.stall_number and frappe.db.exists("ConnectFest Stall", self.stall_number):
			stall_doc = frappe.get_doc("ConnectFest Stall", self.stall_number)
			self.stall_category = stall_doc.tier
			from connectfest.services.bni_members import calculate_stall_price_for_user
			price_info = calculate_stall_price_for_user(
				tier=stall_doc.tier,
				user_mobile=self.mobile_no,
				user_email=self.email,
				is_bni_member=self.is_bni_member,
				custom_base_price=stall_doc.price
			)
			self.amount = price_info.get("total_amount", stall_doc.price)
			if not self.payment_status:
				self.payment_status = "Pending"
		elif self.stall_category and self.stall_category.strip():
			from connectfest.services.pricing import get_tier_pricing
			dynamic_pricing = get_tier_pricing()
			self.amount = dynamic_pricing.get(self.stall_category, 0.0)
			if not self.payment_status:
				self.payment_status = "Pending"
		else:
			self.stall_category = ""
			self.amount = 0.0
			if self.payment_status == "Pending" and not self.stall_number:
				self.payment_status = ""
			if not self.stall_number:
				self.payment_mode = self.payment_mode or ""

	def on_update(self):
		try:
			from connectfest.services.common import append_booking_ledger
			append_booking_ledger(self, action="Paid" if self.payment_status == "Paid" else ("Blocked" if self.payment_mode == "Block" else "Saved"))
		except Exception:
			pass

		if self.stall_number and self.payment_status == "Paid":
			if frappe.db.exists("ConnectFest Stall", self.stall_number):
				stall = frappe.get_doc("ConnectFest Stall", self.stall_number)
				if stall.status != "Booked" or stall.booked_by_registration != (self.registration_id or self.name):
					stall.status = "Booked"
					stall.booked_by_registration = self.registration_id or self.name
					stall.booked_by_name = self.full_name
					stall.booked_by_company = self.company_name
					stall.booked_by_email = self.email
					stall.booked_by_mobile = self.mobile_no
					stall.payment_mode = getattr(self, "payment_mode", None) or "Online"
					stall.hold_token = None
					stall.hold_expires_at = None
					stall.save(ignore_permissions=True)
					frappe.cache().delete(frappe.cache().make_key(f"connectfest:stall_lock:{self.stall_number}"))

	def on_trash(self):
		"""When a registration document is deleted, release its allocated stall back to Available."""
		if self.stall_number and frappe.db.exists("ConnectFest Stall", self.stall_number):
			try:
				stall = frappe.get_doc("ConnectFest Stall", self.stall_number)
				reg_id = self.registration_id or self.name
				if stall.booked_by_registration == reg_id or stall.booked_by_email == self.email:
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
			except Exception:
				pass

			try:
				cache = frappe.cache()
				cache.delete(cache.make_key(f"connectfest:stall_lock:{self.stall_number}"))
				cache.delete_keys(f"cf:stall_lock:{self.stall_number}*")
			except Exception:
				pass


def on_registration_trash(doc, method=None):
	"""Module hook callable from doc_events."""
	doc.on_trash()

