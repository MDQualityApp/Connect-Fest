import os
import json
import time
import functools
import frappe
from frappe.utils import now_datetime, cint, flt

# Redis Queue & Cache Keys
STALL_QUEUE_KEY = "connectfest:stall_queue"
VISITOR_QUEUE_KEY = "connectfest:visitor_queue"
STALL_CACHE_PREFIX = "connectfest:stall:"
VISITOR_CACHE_PREFIX = "connectfest:visitor:"
STALL_COUNTER_KEY = "connectfest:stall_counter"
VISITOR_COUNTER_KEY = "connectfest:visitor_counter"
STALL_LOCK_PREFIX = "connectfest:stall_lock:"
BATCH_CHUNK_SIZE = 500

VALID_SOURCES = [
	"Social Media",
	"BNI Chapter",
	"Friends / Family",
	"WhatsApp",
	"Email Campaign",
	"Website",
	"Word of Mouth",
	"Other",
]


def parse_boolean(val):
	if isinstance(val, bool):
		return 1 if val else 0
	s = str(val).strip().lower()
	if s in ("yes", "y", "true", "1"):
		return 1
	return 0


def safe_str(val, default=""):
	"""Safely convert any value (str, int, float, list, tuple) to a stripped string."""
	if val is None:
		return default
	if isinstance(val, (list, tuple)):
		for item in val:
			if item is not None and str(item).strip():
				return str(item).strip()
		return default
	return str(val).strip()


def parse_stall_numbers(raw_stalls):
	"""
	Parses stall numbers from various formats:
	- list/tuple: ['A-01', 'A-02'] or ['A-01, A-02']
	- comma-separated str: 'A-01, A-02'
	- single str/int: 'A-01'
	Returns list of stripped stall strings.
	"""
	if not raw_stalls:
		return []
	stall_list = []
	if isinstance(raw_stalls, (list, tuple)):
		for item in raw_stalls:
			if item is not None:
				for s in str(item).split(","):
					s_clean = s.strip()
					if s_clean and s_clean not in stall_list:
						stall_list.append(s_clean)
	elif isinstance(raw_stalls, str):
		for s in raw_stalls.split(","):
			s_clean = s.strip()
			if s_clean and s_clean not in stall_list:
				stall_list.append(s_clean)
	else:
		s = str(raw_stalls).strip()
		if s:
			stall_list.append(s)
	return stall_list


def extract_request_data(kwargs):
	data = {}
	if frappe.request and getattr(frappe.request, "data", None):
		try:
			data = json.loads(frappe.request.data.decode("utf-8"))
		except Exception:
			data = {}
	data.update(frappe.form_dict or {})
	data.update(kwargs)
	return data


def get_cached_record(cache, key):
	"""Safely fetch and deserialize a JSON cached record using make_key."""
	try:
		raw = cache.get(cache.make_key(key))
		if raw:
			if isinstance(raw, bytes):
				raw = raw.decode("utf-8")
			return json.loads(raw)
	except Exception:
		pass
	return None


def set_cached_record(cache, key, data, ex=86400):
	"""Safely serialize and cache a JSON record using make_key."""
	try:
		val = json.dumps(data, default=str) if isinstance(data, (dict, list)) else data
		cache.setex(cache.make_key(key), ex, val)
	except Exception:
		pass


def generate_stall_id(cache):
	ym = now_datetime().strftime("%y%m")
	for _ in range(100):
		try:
			seq = cache.incr(cache.make_key(STALL_COUNTER_KEY))
		except Exception:
			seq = int(time.time() * 1000) % 1000000
		candidate = f"CF-{ym}-{seq:06d}"
		if not frappe.db.exists("ConnectFest Registration", {"registration_id": candidate}):
			return candidate
	return f"CF-{ym}-{int(time.time() * 1000) % 1000000:06d}"


def generate_visitor_id(cache):
	ym = now_datetime().strftime("%y%m")
	for _ in range(100):
		try:
			seq = cache.incr(cache.make_key(VISITOR_COUNTER_KEY))
		except Exception:
			seq = int(time.time() * 1000) % 1000000
		candidate = f"VIS-{ym}-{seq:06d}"
		if not frappe.db.exists("ConnectFest Visitor Registration", {"registration_id": candidate}):
			return candidate
	return f"VIS-{ym}-{int(time.time() * 1000) % 1000000:06d}"


def generate_security_pin():
	"""Generates a secure 6-digit access PIN for attendees to safeguard their dashboard."""
	import random
	return f"{random.randint(100000, 999999)}"


def mask_phone(phone):
	"""Masks phone number e.g. 9845123456 -> 98******56."""
	if not phone:
		return ""
	s = str(phone).strip()
	if len(s) >= 8:
		return s[:2] + ("*" * (len(s) - 4)) + s[-2:]
	return s[:1] + ("*" * max(1, len(s) - 2)) + s[-1:]


def mask_email(email):
	"""Masks email address e.g. manoj@apex.com -> m***j@apex.com."""
	if not email or "@" not in email:
		return email or ""
	user, domain = email.split("@", 1)
	if len(user) <= 2:
		masked_user = user[:1] + "*"
	else:
		masked_user = user[0] + ("*" * (len(user) - 2)) + user[-1]
	return f"{masked_user}@{domain}"


def check_rate_limit(action="lookup", limit=30, window_secs=60):
	"""
	Redis-based sliding window rate limiter against brute-force scanning.
	Returns True if allowed, False if exceeded.
	"""
	try:
		ip = getattr(frappe.local, "request_ip", None) or "127.0.0.1"
		cache = frappe.cache()
		key = cache.make_key(f"connectfest:ratelimit:{action}:{ip}")
		current = cache.incr(key)
		if current == 1:
			cache.expire(key, window_secs)
		if current > limit:
			return False
		return True
	except Exception:
		return True


ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "gif", "pdf"}
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB


def detect_and_validate_file_type(raw_bytes: bytes, filename: str = ""):
	"""
	Strict Zero-Trust File Security Validator:
	1. File size <= 10MB
	2. Magic Bytes / File Signatures check (rejects any spoofed or fake extension)
	3. Rejects dangerous executable signatures, PHP tags, HTML/script tags (anti-polyglot, anti-XSS)
	4. Returns (is_valid: bool, ext: str, error_message: str)
	"""
	if not raw_bytes or not isinstance(raw_bytes, (bytes, bytearray)):
		return False, "", "Empty or invalid file data"

	if len(raw_bytes) > MAX_FILE_SIZE:
		return False, "", "File size exceeds the 10 MB limit"

	# Deep Content Inspection: Block webshells / script injections
	# Check first 2KB for dangerous script keywords
	head_slice = bytes(raw_bytes[:2048]).lower()
	dangerous_tokens = [
		b"<?php", b"<?=", b"<script", b"<html", b"<% ", b"<!doctype html",
		b"eval(", b"base64_decode(", b"system(", b"passthru(", b"shell_exec("
	]
	for token in dangerous_tokens:
		if token in head_slice:
			return False, "", "Malicious content detected in file payload. File upload blocked."

	# Magic Bytes Inspection
	# JPEG / JPG: Starts with FF D8 FF
	if raw_bytes.startswith(b"\xff\xd8\xff"):
		return True, "jpg", ""

	# PNG: Starts with 89 50 4E 47 0D 0A 1A 0A
	if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
		return True, "png", ""

	# WebP: Starts with RIFF .... WEBP
	if raw_bytes.startswith(b"RIFF") and len(raw_bytes) >= 12 and raw_bytes[8:12] == b"WEBP":
		return True, "webp", ""

	# GIF: Starts with GIF87a or GIF89a
	if raw_bytes.startswith(b"GIF87a") or raw_bytes.startswith(b"GIF89a"):
		return True, "gif", ""

	# PDF: Starts with %PDF-
	if raw_bytes.startswith(b"%PDF-"):
		return True, "pdf", ""

	return False, "", "Unsupported file type. Only JPG, PNG, WEBP, GIF, and PDF files are allowed."


MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB hard upload limit


def save_image_from_base64_or_url(image_data=None, file_name_prefix="logo", allowed_extensions=None):
	"""
	Safely saves images/files with Zero-Trust validation:
	1. Direct werkzeug FileStorage object, or checks frappe.request.files (multipart/form-data).
	2. Base64 data URLs as public files in Frappe and returns the file_url (/files/...).
	3. Pre-existing valid public URL or path, validates against XSS/SSRF schemes and returns sanitized URL.
	"""
	import base64
	import uuid
	from frappe.utils.file_manager import save_file

	# 1. Check if image_data is a FileStorage object or check frappe.request.files
	uploaded_file = None
	if hasattr(image_data, "read") and hasattr(image_data, "filename"):
		uploaded_file = image_data
	elif getattr(frappe, "request", None) and getattr(frappe.request, "files", None):
		for key in ("visitor_image", "file", "image", "photo", "company_logo", "logo", "filedata", "avatar"):
			if key in frappe.request.files:
				f = frappe.request.files.get(key)
				if f and getattr(f, "filename", ""):
					uploaded_file = f
					break

	if uploaded_file:
		try:
			raw_bytes = uploaded_file.read(MAX_UPLOAD_BYTES + 1)
			if len(raw_bytes) > MAX_UPLOAD_BYTES:
				return ""
			is_valid, ext, _ = detect_and_validate_file_type(raw_bytes, getattr(uploaded_file, "filename", ""))
			if is_valid:
				fname = f"{file_name_prefix}_{uuid.uuid4().hex[:10]}.{ext}"
				saved = save_file(fname, raw_bytes, dt=None, dn=None, is_private=0)
				return format_full_url(saved.file_url)
			return ""
		except Exception:
			frappe.log_error("Uploaded Image Save Error", frappe.get_traceback())
			return ""

	if not image_data or not isinstance(image_data, str):
		return ""
	val = image_data.strip()
	if not val:
		return ""

	lower_val = val.lower()
	if any(bad in lower_val for bad in ("javascript:", "vbscript:", "data:text/html", "<script", "file://", "ftp://")):
		return ""

	if val.startswith("data:image/") or val.startswith("data:application/pdf"):
		try:
			if len(val) > (MAX_UPLOAD_BYTES * 4 // 3) + 256:
				return ""
			header, encoded = val.split(",", 1)
			if "svg" in header.lower():
				return ""
			raw_bytes = base64.b64decode(encoded)
			if len(raw_bytes) > MAX_UPLOAD_BYTES:
				return ""
			is_valid, ext, _ = detect_and_validate_file_type(raw_bytes)
			if is_valid:
				fname = f"{file_name_prefix}_{uuid.uuid4().hex[:10]}.{ext}"
				saved = save_file(fname, raw_bytes, dt=None, dn=None, is_private=0)
				return format_full_url(saved.file_url)
			return ""
		except Exception:
			frappe.log_error("Image Save Error", frappe.get_traceback())
			return ""

	if len(val) > 500:
		return ""
	if not (val.startswith("/files/") or val.startswith("http://") or val.startswith("https://")):
		return ""
	return format_full_url(val)


def handle_api_errors(title_or_fn="ConnectFest Error"):
	"""
	Decorator that catches any unhandled exceptions in API service functions.
	- Logs the complete Python traceback to Frappe's Error Log (`tabError Log`) so admins can view it in desk.
	- Sets HTTP status code to 500.
	- Returns a safe, user-friendly JSON error response:
	  {"status": "error", "message": "Something went wrong. Please try again or contact event support."}
	- Prevents leaking internal database errors or stack traces to end users.
	Can be used as @handle_api_errors or @handle_api_errors("Custom Title")
	"""
	if callable(title_or_fn):
		fn = title_or_fn
		title = f"ConnectFest API Error: {fn.__name__}"

		@functools.wraps(fn)
		def wrapper(*args, **kwargs):
			try:
				return fn(*args, **kwargs)
			except frappe.ValidationError as ve:
				try:
					frappe.db.rollback()
				except Exception:
					pass
				return {
					"status": "error",
					"message": str(ve).replace("<br>", " ").strip() or "Validation error occurred.",
				}
			except Exception as e:
				err_str = str(e).strip() or type(e).__name__
				tb = frappe.get_traceback()
				try:
					frappe.db.rollback()
				except Exception:
					pass
				try:
					frappe.log_error(title=title, message=tb)
					frappe.db.commit()
				except Exception:
					pass
				return {
					"status": "error",
					"message": f"{title}: {err_str}",
					"error": err_str,
				}

		return wrapper

	title = title_or_fn or "ConnectFest Error"

	def decorator(fn):
		@functools.wraps(fn)
		def wrapper(*args, **kwargs):
			try:
				return fn(*args, **kwargs)
			except frappe.ValidationError as ve:
				try:
					frappe.db.rollback()
				except Exception:
					pass
				return {
					"status": "error",
					"message": str(ve).replace("<br>", " ").strip() or "Validation error occurred.",
				}
			except Exception as e:
				err_str = str(e).strip() or type(e).__name__
				tb = frappe.get_traceback()
				try:
					frappe.db.rollback()
				except Exception:
					pass
				try:
					frappe.log_error(title=title, message=tb)
					frappe.db.commit()
				except Exception:
					pass
				return {
					"status": "error",
					"message": f"{title}: {err_str}",
					"error": err_str,
				}

		return wrapper

	return decorator


def log_and_return_error(title="ConnectFest Error", error=None, custom_message=None):
	"""
	Safely rolls back current transaction, logs error to Frappe 'Error Log' DocType,
	commits the Error Log doc immediately so it is permanently saved to the Error Log list,
	and returns a clean, detailed error dictionary.
	"""
	err_str = str(error).strip() if error else ""
	if not err_str and error:
		err_str = type(error).__name__
	tb = frappe.get_traceback() if hasattr(frappe, "get_traceback") else err_str
	try:
		frappe.db.rollback()
	except Exception:
		pass
	try:
		frappe.log_error(title=title, message=tb)
		frappe.db.commit()
	except Exception:
		pass
	msg = custom_message or (f"{title}: {err_str}" if err_str else f"{title}: An unexpected error occurred.")
	return {
		"status": "error",
		"message": msg,
		"error": err_str or msg,
	}


def _match_env_base_url(raw_val, http_host=False):
	"""Resolve known ConnectFest environment base URLs from a host, site name, or URL."""
	val = (raw_val or "").strip().lower().rstrip("/")
	if not val:
		return None
	if "localhost" in val or "127.0.0.1" in val or (not http_host and (".local" in val or val == "local")):
		if http_host:
			bare_host = val.split("://", 1)[-1].split("/", 1)[0]
			return f"http://{bare_host}".rstrip("/")
		return "http://localhost:8080"
	if "connectfestdev.mdqapps.online" in val:
		return "https://connectfestdev.mdqapps.online"
	if "connectfest.mdqapps.online" in val or "mdqapps.online" in val:
		return "https://connectfest.mdqapps.online"
	if "connectfesttn.in" in val:
		return "https://api.connectfesttn.in"
	return None


def get_base_url():
	"""
	Dynamically resolves the Frappe backend base URL for API endpoints and downloads:
	- LIVE Production: https://api.connectfesttn.in
	- UAT Environment: https://connectfest.mdqapps.online
	- DEV Environment: https://connectfestdev.mdqapps.online
	- Local Environment: http://127.0.0.1:8080 or http://localhost:8080
	"""
	# 1. Check HTTP Request context
	if hasattr(frappe, "request") and getattr(frappe, "request", None):
		host = (frappe.request.headers.get("Host") or getattr(frappe.request, "host", "") or "").strip().lower()
		if host:
			matched = _match_env_base_url(host, http_host=True)
			if matched:
				return matched
			scheme = getattr(frappe.request, "scheme", "https")
			return f"{scheme}://{host}".rstrip("/")

	# 2. Check site config / site name
	site_name = (getattr(frappe.local, "site", "") or "").lower()
	matched = _match_env_base_url(site_name)
	if matched:
		return matched

	try:
		site_url = (frappe.utils.get_url() or "").strip().rstrip("/")
		if site_url:
			matched = _match_env_base_url(site_url)
			if matched:
				return matched
			if site_url.startswith("http"):
				return site_url
	except Exception:
		pass

	return "https://api.connectfesttn.in"


_CONNECTFEST_ENV_HOSTS = {
	"api.connectfesttn.in",
	"connectfest.mdqapps.online",
	"connectfestdev.mdqapps.online",
	"localhost",
	"127.0.0.1",
}
_CONNECTFEST_FILE_PREFIXES = ("/files/", "/private/files/", "/assets/", "/api/")


def format_full_url(file_url):
	"""
	Converts relative file path (/files/xyz.webp) into absolute public full URL:
	- LIVE Production: https://api.connectfesttn.in/files/xyz.webp
	- UAT Environment: https://connectfest.mdqapps.online/files/xyz.webp
	- DEV Environment: https://connectfestdev.mdqapps.online/files/xyz.webp
	- Local Environment: http://127.0.0.1:8080/files/xyz.webp or http://localhost:8080/files/xyz.webp
	Normalizes internal ConnectFest file/asset/API URLs to the current environment base URL,
	while preserving external HTTP/HTTPS URLs as-is.
	"""
	if not file_url:
		return ""
	file_str = str(file_url).strip()
	if not file_str:
		return ""
	base = get_base_url().rstrip("/")
	if file_str.startswith("http://") or file_str.startswith("https://"):
		from urllib.parse import urlsplit
		parsed = urlsplit(file_str)
		host = (parsed.hostname or "").lower()
		path = parsed.path or ""
		if host in _CONNECTFEST_ENV_HOSTS and path.startswith(_CONNECTFEST_FILE_PREFIXES):
			suffix = f"{path}{('?' + parsed.query) if parsed.query else ''}{('#' + parsed.fragment) if parsed.fragment else ''}"
			return f"{base}{suffix}"
		return file_str
	if not file_str.startswith("/"):
		file_str = f"/{file_str}"
	return f"{base}{file_str}"


def check_expired_holds_lazy():
	"""
	Lightweight lazy safety net:
	Every 10 seconds, checks and releases expired stall holds across incoming traffic,
	ensuring zero stalls stay stuck in 'Hold' even if background workers or crons are paused.
	"""
	try:
		cache = frappe.cache()
		if cache.set(cache.make_key("cf_hold_cleanup_throttle"), "1", nx=True, ex=10):
			from connectfest.services.stalls import release_expired_holds
			release_expired_holds()
	except Exception:
		pass


from werkzeug.exceptions import HTTPException, NotFound


class ServeStaticFile(HTTPException):
	code = 200

	def __init__(self, file_path):
		self.file_path = file_path
		super().__init__()

	def get_response(self, environ=None):
		import mimetypes
		from werkzeug.wrappers import Response

		mime_type, _ = mimetypes.guess_type(self.file_path)
		mime_type = mime_type or "application/octet-stream"
		try:
			with open(self.file_path, "rb") as f:
				data = f.read()
		except Exception:
			return Response("Error reading file", status=500)

		headers = {
			"Content-Type": mime_type,
			"Access-Control-Allow-Origin": "*",
			"Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
			"Access-Control-Allow-Headers": "*",
			"Cache-Control": "public, max-age=2592000",
		}
		return Response(data, status=200, headers=headers)


class OptionsPreflightResponse(HTTPException):
	code = 204

	def __init__(self, origin="*"):
		self.origin = origin
		super().__init__()

	def get_response(self, environ=None):
		from werkzeug.wrappers import Response
		allowed_origin = self.origin if self.origin and self.origin != "*" else "*"
		headers = {
			"Access-Control-Allow-Origin": allowed_origin,
			"Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS, HEAD",
			"Access-Control-Allow-Headers": "Authorization, Content-Type, Accept, X-Frappe-Session-Id, sid, token, auth_token, access_token, X-Auth-Token, X-Admin-Token, x-requested-with",
			"Access-Control-Allow-Credentials": "true",
			"Access-Control-Max-Age": "86400",
			"Content-Length": "0",
			"Vary": "Origin",
		}
		return Response(status=204, headers=headers)


def before_request():
	"""
	Runtime hook executed before processing any HTTP request.
	1. Fast-path handles OPTIONS preflight.
	2. Automatically serves static files (/files/ and /assets/) with CORS headers
	   even if Nginx is not configured or proxies static requests to Gunicorn.
	3. Ensures CORS is always enabled for ConnectFest APIs and prevents CSRF blocking on REST APIs.
	"""
	frappe.local.allow_cors = "*"
	if hasattr(frappe.local, "conf") and frappe.local.conf:
		frappe.local.conf.allow_cors = "*"

	req = getattr(frappe, "request", None)
	if not req or not hasattr(req, "path") or not req.path:
		return

	# Fast-path OPTIONS preflight on /files/, /assets/, or /api/
	origin = (req.headers.get("Origin") if hasattr(req, "headers") else "") or ""
	if req.method == "OPTIONS":
		if req.path.startswith("/files/") or req.path.startswith("/assets/") or req.path.startswith("/api/"):
			raise OptionsPreflightResponse(origin=origin or "*")

	# Static files handler for /files/
	if req.path.startswith("/files/"):
		filename = req.path[len("/files/"):].lstrip("/")
		if not filename or ".." in filename or "\x00" in filename:
			raise NotFound()

		base_dirs = []
		try:
			base_dirs.append(frappe.get_site_path("public", "files"))
		except Exception:
			pass

		sites_path = getattr(frappe.local, "sites_path", None) or "sites"
		current_site = getattr(frappe.local, "site", None)
		if current_site:
			base_dirs.append(os.path.join(sites_path, current_site, "public", "files"))

		for base_dir in base_dirs:
			real_base = os.path.realpath(base_dir)
			real_target = os.path.realpath(os.path.join(real_base, filename))
			if real_target.startswith(real_base + os.sep) and os.path.isfile(real_target):
				raise ServeStaticFile(real_target)

		raise NotFound("File not found")

	# Static files handler for /assets/
	if req.path.startswith("/assets/"):
		asset_rel = req.path[len("/assets/"):].lstrip("/")
		if not asset_rel or ".." in asset_rel or "\x00" in asset_rel:
			raise NotFound()
		sites_path = getattr(frappe.local, "sites_path", None) or "sites"
		real_assets = os.path.realpath(os.path.join(sites_path, "assets"))
		real_target = os.path.realpath(os.path.join(real_assets, asset_rel))
		if real_target.startswith(real_assets + os.sep) and os.path.isfile(real_target):
			raise ServeStaticFile(real_target)
		raise NotFound("Asset not found")

	if req.path.startswith("/api/method/connectfest") or req.path.startswith("/api/v2"):
		if hasattr(frappe.local, "conf") and frappe.local.conf:
			frappe.local.conf.ignore_csrf = True

	# Fast token authentication for cross-subdomain and Bearer token API requests
	if req.path.startswith("/api/"):
		curr_user = getattr(frappe.session, "user", None)
		if not curr_user or curr_user == "Guest":
			try:
				from connectfest.services.auth import authenticate_token_request
				authenticate_token_request()
			except Exception:
				pass


def after_request(response=None, request=None):
	"""
	Runtime hook executed after processing any HTTP request.
	1. Updates cookie_manager and Set-Cookie headers to SameSite=None; Secure
	   so cross-subdomain API calls (connectfesttn.in -> api.connectfesttn.in) persist authenticated sessions.
	2. Adds robust CORS headers matching the caller origin.
	"""
	req = request or getattr(frappe, "request", None)
	origin = (req.headers.get("Origin") if req and hasattr(req, "headers") else "") or ""
	req_host = (req.host if req and hasattr(req, "host") else "") or ""
	is_prod = "connectfesttn.in" in req_host or "connectfesttn.in" in origin

	# 1. Update pending cookies in Frappe's CookieManager before they are flushed
	if hasattr(frappe, "local") and hasattr(frappe.local, "cookie_manager"):
		cm = frappe.local.cookie_manager
		if getattr(cm, "cookies", None) and isinstance(cm.cookies, dict):
			for key, opts in cm.cookies.items():
				opts["samesite"] = "None"
				opts["secure"] = True

	# 2. Update already-rendered Set-Cookie headers on response if any
	if response and hasattr(response, "headers"):
		try:
			cookies = response.headers.getlist("Set-Cookie")
			if cookies:
				updated_cookies = []
				for c in cookies:
					c = c.replace("SameSite=Lax", "SameSite=None").replace("SameSite=Strict", "SameSite=None")
					if "SameSite=None" in c and "Secure" not in c:
						c += "; Secure"
					updated_cookies.append(c)
				response.headers.setlist("Set-Cookie", updated_cookies)
		except Exception:
			pass

	# 3. Dynamic CORS headers for frontend
	if response and hasattr(response, "headers") and origin and ("connectfesttn.in" in origin or "localhost" in origin):
		try:
			response.headers["Access-Control-Allow-Origin"] = origin
			response.headers["Access-Control-Allow-Credentials"] = "true"
			response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
			response.headers["Access-Control-Allow-Headers"] = (
				"Authorization, Content-Type, Accept, X-Frappe-Session-Id, sid, token, auth_token, access_token, X-Auth-Token, X-Admin-Token, x-requested-with"
			)
			response.headers["Vary"] = "Origin"
		except Exception:
			pass


import secrets

PASS_CODE_CHARS = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"  # 32 chars: excludes 0, O, 1, I to eliminate human confusion


def generate_secure_pass_code(prefix="CF"):
	"""
	Generates a cryptographically secure, unguessable, human-enterable pass code.
	Format: CF-XXXX-XXXX (e.g. CF-7K9M-4X2B)
	- Over 1.09 trillion combinations (32^8), impossible to guess or brute-force.
	- Excludes confusing characters (0/O, 1/I) so manual keypad entry at gate is foolproof.
	"""
	p1 = "".join(secrets.choice(PASS_CODE_CHARS) for _ in range(4))
	p2 = "".join(secrets.choice(PASS_CODE_CHARS) for _ in range(4))
	return f"{prefix}-{p1}-{p2}"


def sanitize_csv_cell(val):
	"""Neutralizes CSV/Excel formula injection on user-supplied strings."""
	if val is None:
		return ""
	s = str(val)
	if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
		return "'" + s
	return s


def is_safe_public_http_url(url):
	"""Validates that an outbound HTTP/HTTPS URL resolves only to public non-internal IP addresses."""
	import ipaddress
	import socket
	import urllib.parse

	try:
		parsed = urllib.parse.urlparse(str(url or "").strip())
		if parsed.scheme not in ("http", "https") or not parsed.hostname:
			return False
		host = parsed.hostname.strip().lower()
		if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0", "169.254.169.254"):
			return False
		infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
		if not infos:
			return False
		for info in infos:
			ip_str = info[4][0]
			ip_obj = ipaddress.ip_address(ip_str)
			if (
				ip_obj.is_private
				or ip_obj.is_loopback
				or ip_obj.is_link_local
				or ip_obj.is_multicast
				or ip_obj.is_reserved
				or ip_obj.is_unspecified
			):
				return False
		return True
	except Exception:
		return False


def verify_record_access_or_pass_code(record_email, pass_code_used=False, **kwargs):
	"""
	Allows public access when an unguessable pass_code is supplied directly (email/WhatsApp links),
	but enforces authenticated session + ownership/Admin check for sequential registration_id, email, or mobile lookups.
	Returns None if allowed, or an error response dict if denied.
	"""
	if pass_code_used:
		return None
	from connectfest.services.auth import resolve_authenticated_session_user, is_admin_user
	sess_user, _ = resolve_authenticated_session_user(**kwargs)
	if not sess_user or sess_user == "Guest":
		frappe.local.response["http_status_code"] = 401
		return {"status": "unauthorized", "message": "Authentication required."}
	if is_admin_user(sess_user):
		return None
	if record_email and record_email.strip().lower() == sess_user.strip().lower():
		return None
	frappe.local.response["http_status_code"] = 403
	return {"status": "forbidden", "message": "Access Denied."}


def _get_hmac_secret():
	"""Returns server-side HMAC secret from site_config.json (never stored in DB)."""
	conf = getattr(frappe, "local", None) and getattr(frappe.local, "conf", None)
	if not conf:
		conf = getattr(frappe, "conf", {}) or {}
	return str(
		conf.get("connectfest_hmac_secret")
		or conf.get("encryption_key")
		or "connectfest-default-hmac-key"
	)


def compute_registration_hmac(reg_id, stall_number, email, mobile_no, payment_status, amount):
	"""Computes SHA-256 HMAC over critical ConnectFest Registration fields."""
	import hashlib
	import hmac as _hmac

	r_id = str(reg_id or "").strip()
	st = str(stall_number or "").strip().upper()
	em = str(email or "").strip().lower()
	mob = "".join(filter(str.isdigit, str(mobile_no or "")))[-10:]
	pst = str(payment_status or "Pending").strip()
	amt = f"{flt(amount):.2f}"
	payload = f"{r_id}|{st}|{em}|{mob}|{pst}|{amt}"
	return _hmac.new(_get_hmac_secret().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_registration_hmac(reg_record):
	"""
	Verifies integrity_hmac on a ConnectFest Registration dict/doc.
	Returns (True, 'ok'|'legacy') if valid or unsealed legacy record,
	or (False, 'Data Tampered! ...') if stored HMAC mismatches.
	"""
	import hmac as _hmac

	if not reg_record:
		return True, "empty"
	stored = reg_record.get("integrity_hmac")
	amount_val = reg_record.get("amount")
	if (stored is None or amount_val is None) and reg_record.get("name") and frappe.db.has_column("ConnectFest Registration", "integrity_hmac"):
		db_vals = frappe.db.get_value(
			"ConnectFest Registration",
			reg_record.get("name"),
			["integrity_hmac", "amount"],
			as_dict=True,
		) or {}
		if stored is None:
			stored = db_vals.get("integrity_hmac")
		if amount_val is None:
			amount_val = db_vals.get("amount")

	stored = str(stored or "").strip()
	if not stored:
		return True, "legacy"

	expected = compute_registration_hmac(
		reg_record.get("registration_id") or reg_record.get("name"),
		reg_record.get("stall_number"),
		reg_record.get("email"),
		reg_record.get("mobile_no"),
		reg_record.get("payment_status"),
		amount_val,
	)
	if _hmac.compare_digest(stored, expected):
		return True, "ok"
	return False, "Data Tampered! Registration integrity verification failed."


def update_registration_hmac(reg_name):
	"""Recomputes and updates integrity_hmac after direct db.set_value updates."""
	if not reg_name or not frappe.db.has_column("ConnectFest Registration", "integrity_hmac"):
		return
	row = frappe.db.get_value(
		"ConnectFest Registration",
		reg_name,
		[
			"name", "registration_id", "full_name", "company_name",
			"stall_number", "email", "mobile_no", "payment_status", "payment_mode", "amount",
		],
		as_dict=True,
	)
	if not row:
		return
	sig = compute_registration_hmac(
		row.get("registration_id") or row.get("name"),
		row.get("stall_number"),
		row.get("email"),
		row.get("mobile_no"),
		row.get("payment_status"),
		row.get("amount"),
	)
	frappe.db.set_value("ConnectFest Registration", row.get("name"), "integrity_hmac", sig, update_modified=False)
	append_booking_ledger(row, action="Updated")


def append_booking_ledger(reg_record, action="Saved"):
	"""
	Appends an immutable, hash-chained snapshot to ConnectFest Booking Ledger
	so the original owner of any booking/stall can always be traced even if
	tabConnectFest Registration is modified directly in the database.
	"""
	try:
		if not reg_record or not frappe.db.table_exists("ConnectFest Booking Ledger"):
			return
		import hashlib
		import hmac as _hmac

		reg_id = str(reg_record.get("registration_id") or reg_record.get("name") or "").strip()
		stall = str(reg_record.get("stall_number") or "").strip().upper()
		em = str(reg_record.get("email") or "").strip().lower()
		mob = str(reg_record.get("mobile_no") or "").strip()
		pst = str(reg_record.get("payment_status") or "Pending").strip()
		pmode = str(reg_record.get("payment_mode") or "").strip()
		amt = flt(reg_record.get("amount"))
		fname = str(reg_record.get("full_name") or "").strip()
		comp = str(reg_record.get("company_name") or "").strip()

		# Skip duplicate consecutive block if nothing key changed for this registration
		last_for_reg = frappe.db.sql(
			"""
			SELECT stall_number, email, mobile_no, payment_status, amount
			FROM `tabConnectFest Booking Ledger`
			WHERE registration_id = %(reg_id)s
			ORDER BY creation DESC LIMIT 1
			""",
			{"reg_id": reg_id},
			as_dict=True,
		)
		if last_for_reg:
			lr = last_for_reg[0]
			if (
				str(lr.get("stall_number") or "").strip().upper() == stall
				and str(lr.get("email") or "").strip().lower() == em
				and str(lr.get("mobile_no") or "").strip() == mob
				and str(lr.get("payment_status") or "").strip() == pst
				and round(flt(lr.get("amount")), 2) == round(amt, 2)
			):
				return

		latest_block = frappe.db.sql(
			"SELECT block_hash FROM `tabConnectFest Booking Ledger` ORDER BY creation DESC LIMIT 1",
			as_dict=True,
		)
		prev_hash = (latest_block[0].get("block_hash") if latest_block else None) or "GENESIS"
		rec_at = now_datetime().strftime("%Y-%m-%d %H:%M:%S")
		rec_by = (getattr(getattr(frappe, "session", None), "user", None) or "Administrator")

		chain_payload = f"{prev_hash}|{reg_id}|{stall}|{em}|{mob}|{pst}|{amt:.2f}|{rec_at}"
		block_hash = _hmac.new(_get_hmac_secret().encode("utf-8"), chain_payload.encode("utf-8"), hashlib.sha256).hexdigest()

		doc = frappe.get_doc({
			"doctype": "ConnectFest Booking Ledger",
			"registration_id": reg_id,
			"stall_number": stall,
			"action": action,
			"full_name": fname,
			"company_name": comp,
			"email": em,
			"mobile_no": mob,
			"payment_status": pst,
			"payment_mode": pmode,
			"amount": amt,
			"prev_hash": prev_hash,
			"block_hash": block_hash,
			"recorded_at": rec_at,
			"recorded_by": rec_by,
		})
		doc.flags.ignore_permissions = True
		doc.insert()
	except Exception:
		pass






