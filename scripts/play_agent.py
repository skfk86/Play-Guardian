#!/usr/bin/env python3
"""Play Agent: a thin command-line tool over the Google Play Developer API
and the Play Developer Reporting API.

Claude (or a person) runs it through the "Play Agent" GitHub Actions workflow.
Sign-in is keyless by default: the workflow gets a one-hour access token through
Workload Identity Federation (PLAY_ACCESS_TOKEN). A service-account JSON key in the
secret PLAY_SERVICE_ACCOUNT_JSON is only a fallback. Neither is ever printed.

Every command prints a readable Arabic Markdown report and one machine line
that starts with "PLAY_AGENT_JSON " so a script can read the result from the
run's log. Reviewer names are never printed, because Actions logs of a
public repository can be read by anyone.

Commands:
  resolve   --app ALIAS|PACKAGE                     -> package/repo for the workflow
  status    --app A                                 -> tracks and releases
  upload    --app A --aab FILE --track T [...]      -> upload a bundle and release it on a track
  promote   --app A --from-track T1 --track T2 [...] -> move the latest release to another track
  listing   --app A --dir DIR                       -> update store texts (and images if present)
  details   --app A                                 -> read-only: contact details, store texts and image counts
  reviews   --app A                                 -> recent reviews (Google returns about the last 7 days)
  reply     --app A --review-id ID --text TEXT      -> public reply to one review
  vitals    --app A                                 -> crash and ANR rates, last 7 available days
  report    [--app A]                               -> status + reviews + vitals (all apps when no --app)
  apps                                              -> every app this account can see (name + package)
  audit     [--app A]                               -> read-only: tracks + listing details + reviews + vitals as JSON
  subcreate --app A [--name TEMPLATE] --text 'id|m|y|title[|trialDays];...' -> create subscriptions (skips existing; no template = all regions)
  subs      --app A                                 -> read-only: subscriptions, base plans, state, US price
  signing   --app A [--text VERSION_CODE]           -> read-only: SHA-1/SHA-256 of the Play App Signing key
  align     --app A                                 -> put the live production version on every testing track
                                                       (replaces old/halted/empty-draft test releases in one edit)

Use --dry-run to print the requests without calling Google (for testing).
"""
import argparse
import datetime as dt
import glob
import json
import os
import pathlib
import sys

API = "https://androidpublisher.googleapis.com/androidpublisher/v3/applications"
UPLOAD = "https://androidpublisher.googleapis.com/upload/androidpublisher/v3/applications"
REP = "https://playdeveloperreporting.googleapis.com/v1beta1"
SCOPES = [
    "https://www.googleapis.com/auth/androidpublisher",
    "https://www.googleapis.com/auth/playdeveloperreporting",
]
ROOT = pathlib.Path(__file__).resolve().parent.parent
TRACKS = ("internal", "alpha", "beta", "production")
TRACK_AR = {"internal": "الاختبار الداخلي", "alpha": "الاختبار المغلق", "beta": "الاختبار المفتوح",
            "production": "الإنتاج (كل المستخدمين)"}
IMAGE_TYPES = ("icon", "featureGraphic", "phoneScreenshots", "sevenInchScreenshots",
               "tenInchScreenshots", "tvBanner")

OUT = {"ok": True, "command": None, "apps": []}
MD = []


# ---------------------------------------------------------------- output

def say(line=""):
    MD.append(line)


def finish(code=0):
    text = "\n".join(MD)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    print("PLAY_AGENT_JSON " + json.dumps(OUT, ensure_ascii=False, separators=(",", ":")))
    sys.exit(code)


class PlayError(Exception):
    def __init__(self, status, message, raw=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.raw = raw


HINTS = [
    ("does not have permission", "حساب الخدمة ما عنده صلاحية على التطبيق ده. ادعُ بريد حساب الخدمة في Play Console > Users and permissions وأعطه صلاحيات التطبيق."),
    ("caller does not have permission", "حساب الخدمة ما عنده صلاحية. راجع الدعوة في Users and permissions."),
    ("package not found", "التطبيق ما موجود في حسابك في جوجل بلاي، أو أول نسخة ما اترفعت يدويًا لسه."),
    ("only releases with status draft", "التطبيق لسه ما اتنشر أبدًا، فجوجل بتقبل النسخ كمسودة (draft) بس. أعد التشغيل بحالة draft وكمّل أول نشر من الكونسول."),
    ("before you chose your app signing key", "النسخة دي اترفعت قبل تفعيل توقيع جوجل (Play App Signing)، فما بتتنقل لمسار تاني. محتاج بناء جديد موقّع بمفتاح الرفع."),
    ("version code", "رقم النسخة (versionCode) مستخدم قبل كده. لازم بناء جديد برقم أكبر."),
    ("has not been used in project", "الـ API ما مفعّل في مشروع Google Cloud. فعّل Google Play Android Developer API و Google Play Developer Reporting API."),
    ("is disabled", "الـ API ما مفعّل في مشروع Google Cloud."),
    ("invalid_grant", "مفتاح حساب الخدمة غير صالح أو اتحذف. اعمل مفتاح جديد وحدّث السر PLAY_SERVICE_ACCOUNT_JSON."),
    ("invalid authentication credentials", "تصريح الدخول لجوجل ما اتقبل. راجع إعداد الدخول بدون مفتاح (Workload Identity)."),
]


def hint_for(msg):
    low = (msg or "").lower()
    for key, text in HINTS:
        if key in low:
            return text
    return ""


# ---------------------------------------------------------------- http

class DrySession:
    """Prints requests and returns canned answers. No network."""

    def __init__(self):
        self.calls = []

    def request(self, method, url, **kw):
        body = kw.get("json")
        self.calls.append({"method": method, "url": url, "json": body,
                           "data_len": len(kw["data"]) if kw.get("data") is not None else None})
        print(f"[dry-run] {method} {url}" + (f" {json.dumps(body, ensure_ascii=False)}" if body else ""),
              file=sys.stderr)
        return _FakeResp(self._answer(method, url))

    @staticmethod
    def _answer(method, url):
        if url.endswith("/edits") and method == "POST":
            return {"id": "dry-edit"}
        if "/bundles" in url:
            return {"versionCode": 101, "sha256": "x"}
        if url.endswith("/tracks") and method == "GET":
            return {"tracks": [
                {"track": "internal", "releases": [{"name": "1.2.0", "versionCodes": ["101"], "status": "completed",
                                                    "releaseNotes": [{"language": "ar", "text": "تحسينات"}]}]},
                {"track": "production", "releases": [{"name": "1.1.0", "versionCodes": ["90"], "status": "completed"}]},
            ]}
        if "/tracks/" in url and method == "GET":
            return {"track": url.rsplit("/", 1)[1], "releases": [
                {"name": "1.2.0", "versionCodes": ["101"], "status": "completed",
                 "releaseNotes": [{"language": "ar", "text": "تحسينات"}]}]}
        if "/reviews" in url and method == "GET":
            return {"reviews": [{"reviewId": "dry-1", "authorName": "SECRET NAME", "comments": [
                {"userComment": {"text": "\tالتطبيق ممتاز", "starRating": 5, "reviewerLanguage": "ar",
                                 "appVersionName": "1.1.0", "lastModified": {"seconds": "1766400000"}}}]},
                {"reviewId": "dry-2", "comments": [
                    {"userComment": {"text": "بيقفل براهو", "starRating": 1, "reviewerLanguage": "ar",
                                     "lastModified": {"seconds": "1766300000"}}},
                    {"developerComment": {"text": "شكرًا", "lastModified": {"seconds": "1766310000"}}}]}]}
        if url.endswith("MetricSet") and method == "GET":
            return {"freshnessInfo": {"freshnesses": [{"aggregationPeriod": "DAILY", "latestEndTime": {
                "year": 2026, "month": 12, "day": 21, "timeZone": {"id": "America/Los_Angeles"}}}]}}
        if url.endswith(":query"):
            m = "anrRate" if "anr" in url else "crashRate"
            return {"rows": [{"startTime": {"year": 2026, "month": 12, "day": d}, "metrics": [
                {"metric": m, "decimalValue": {"value": "0.004"}},
                {"metric": "distinctUsers", "decimalValue": {"value": "250"}}]} for d in (19, 20)]}
        return {}


class _FakeResp:
    def __init__(self, data):
        self._d = data
        self.status_code = 200
        self.content = b"{}"
        self.text = json.dumps(data)

    def json(self):
        return self._d


def make_session(dry):
    if dry:
        return DrySession()
    token = os.environ.get("PLAY_ACCESS_TOKEN", "").strip()
    if token:  # keyless: short-lived token from Workload Identity Federation (google-github-actions/auth)
        import requests
        s = requests.Session()
        s.headers["Authorization"] = f"Bearer {token}"
        return s
    raw = os.environ.get("PLAY_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw:
        raise PlayError(0, "ما في طريقة دخول لجوجل: لا متغيرات الدخول بدون مفتاح (GCP_WIF_PROVIDER و GCP_SERVICE_ACCOUNT) ولا السر PLAY_SERVICE_ACCOUNT_JSON.")
    try:
        info = json.loads(raw)
    except ValueError:
        raise PlayError(0, "السر PLAY_SERVICE_ACCOUNT_JSON ما ملف JSON صحيح. انسخ محتوى ملف المفتاح كامل.")
    from google.oauth2 import service_account
    from google.auth.transport.requests import AuthorizedSession
    creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    return AuthorizedSession(creds)


def call(s, method, url, ok_empty=False, **kw):
    r = s.request(method, url, timeout=kw.pop("timeout", 120), **kw)
    if r.status_code >= 400:
        msg = r.text
        try:
            msg = r.json().get("error", {}).get("message", msg)
        except ValueError:
            pass
        raise PlayError(r.status_code, msg)
    if not r.content:
        return {}
    try:
        return r.json()
    except ValueError:
        if ok_empty:
            return {}
        raise


# ---------------------------------------------------------------- apps

def load_apps():
    f = ROOT / "apps.json"
    if not f.exists():
        return {}
    return json.loads(f.read_text(encoding="utf-8")).get("apps", {})


def resolve(app):
    apps = load_apps()
    if app in apps:
        a = dict(apps[app])
        a["alias"] = app
        return a
    for alias, a in apps.items():
        if a.get("package") == app:
            a = dict(a)
            a["alias"] = alias
            return a
    if "." in app:
        return {"alias": app, "package": app, "repo": "", "name": app}
    raise PlayError(0, f"التطبيق '{app}' ما موجود في apps.json. أضفه أو اكتب اسم الحزمة كامل.")


# ---------------------------------------------------------------- edits

class Edit:
    def __init__(self, s, pkg):
        self.s, self.pkg = s, pkg
        self.id = call(s, "POST", f"{API}/{pkg}/edits", json={})["id"]
        self.base = f"{API}/{pkg}/edits/{self.id}"

    def get(self, path):
        return call(self.s, "GET", f"{self.base}/{path}")

    def put(self, path, body):
        return call(self.s, "PUT", f"{self.base}/{path}", json=body)

    def patch(self, path, body):
        return call(self.s, "PATCH", f"{self.base}/{path}", json=body)

    def commit(self):
        try:
            return call(self.s, "POST", f"{self.base}:commit")
        except PlayError as e:
            if "changesnotsentforreview" in e.message.lower().replace(" ", ""):
                res = call(self.s, "POST", f"{self.base}:commit?changesNotSentForReview=true")
                say("> التغيير اتحفظ لكن جوجل طلبت إرساله للمراجعة يدويًا: افتح Play Console > Publishing overview واضغط Send for review.")
                OUT["needs_manual_review_send"] = True
                return res
            raise

    def abandon(self):
        try:
            call(self.s, "DELETE", self.base, ok_empty=True)
        except PlayError:
            pass


def notes_list(notes_ar, notes_en):
    out = []
    if notes_ar:
        out.append({"language": "ar", "text": notes_ar[:500]})
    if notes_en:
        out.append({"language": "en-US", "text": notes_en[:500]})
    return out


def release_body(version_codes, status, rollout, notes, name=None):
    rel = {"versionCodes": [str(v) for v in version_codes], "status": status}
    if name:
        rel["name"] = name
    if notes:
        rel["releaseNotes"] = notes
    if status == "completed" and rollout is not None and 0 < rollout < 100:
        rel["status"] = "inProgress"
        rel["userFraction"] = round(rollout / 100.0, 4)
    return rel


def fmt_release(r):
    vc = ",".join(r.get("versionCodes", []) or ["-"])
    frac = r.get("userFraction")
    extra = f" ({round(frac * 100, 2)}% من المستخدمين)" if frac else ""
    return f"{r.get('name') or '-'} | النسخة {vc} | {r.get('status')}{extra}"


# ---------------------------------------------------------------- commands

def cmd_status(s, app, entry):
    e = Edit(s, app["package"])
    try:
        tracks = e.get("tracks").get("tracks", [])
    finally:
        e.abandon()
    say(f"#### المسارات والنسخ")
    entry["tracks"] = []
    if not tracks:
        say("- ما في أي نسخة في أي مسار.")
    for t in tracks:
        rels = t.get("releases", [])
        entry["tracks"].append({"track": t["track"], "releases": rels})
        if not rels:
            continue
        say(f"- **{TRACK_AR.get(t['track'], t['track'])}:**")
        for r in rels:
            say(f"  - {fmt_release(r)}")


def cmd_upload(s, app, entry, a):
    files = [a.aab] if a.aab and os.path.isfile(a.aab) else sorted(glob.glob(os.path.join(a.aab or "dist", "*.aab")))
    if len(files) != 1:
        raise PlayError(0, f"لازم ملف AAB واحد بالضبط، لقيت {len(files)}.")
    aab = files[0]
    e = Edit(s, app["package"])
    try:
        with open(aab, "rb") as f:
            data = f.read()
        up = call(s, "POST", f"{UPLOAD}/{app['package']}/edits/{e.id}/bundles?uploadType=media",
                  data=data, headers={"Content-Type": "application/octet-stream"}, timeout=900)
        vc = up["versionCode"]
        rel = release_body([vc], a.release_status, a.rollout, notes_list(a.notes_ar, a.notes_en), a.name)
        e.put(f"tracks/{a.track}", {"track": a.track, "releases": [rel]})
        e.commit()
    except Exception:
        e.abandon()
        raise
    entry.update({"uploaded_version_code": vc, "track": a.track, "release": rel})
    say(f"- اترفعت النسخة **{vc}** ({os.path.basename(aab)}, {len(data) // 1024} KB)")
    say(f"- المسار: **{TRACK_AR.get(a.track, a.track)}**، الحالة: {rel['status']}"
        + (f"، {a.rollout}% من المستخدمين" if rel.get("userFraction") else ""))


def cmd_promote(s, app, entry, a):
    if a.from_track == a.track:
        raise PlayError(0, "المسار المصدر والهدف نفس الشي.")
    e = Edit(s, app["package"])
    try:
        from urllib.parse import quote
        src = e.get(f"tracks/{quote(a.from_track, safe='')}").get("releases", [])
        src = [r for r in src if r.get("versionCodes") and r.get("status") in ("completed", "inProgress")]
        if not src:
            raise PlayError(0, f"ما في نسخة منشورة في {TRACK_AR.get(a.from_track, a.from_track)} عشان أنقلها.")
        latest = max(src, key=lambda r: max(int(v) for v in r["versionCodes"]))
        notes = notes_list(a.notes_ar, a.notes_en) or latest.get("releaseNotes")
        rel = release_body(latest["versionCodes"], a.release_status, a.rollout, notes, latest.get("name"))
        from urllib.parse import quote
        e.put(f"tracks/{quote(a.track, safe='')}", {"track": a.track, "releases": [rel]})
        e.commit()
    except Exception:
        e.abandon()
        raise
    entry.update({"promoted": rel, "from": a.from_track, "to": a.track})
    say(f"- نقلت النسخة {','.join(rel['versionCodes'])} من **{TRACK_AR.get(a.from_track, a.from_track)}** إلى **{TRACK_AR.get(a.track, a.track)}** ({rel['status']})")


def cmd_align(s, app, entry, a):
    from urllib.parse import quote
    e = Edit(s, app["package"])
    changed = []
    try:
        tracks = e.get("tracks").get("tracks", [])
        prod = next((t for t in tracks if t["track"] == "production"), None)
        live = [r for r in (prod or {}).get("releases", []) if r.get("status") == "completed" and r.get("versionCodes")]
        if not live:  # app not in production yet: use the newest fully released build on any track
            live = [r for t in tracks for r in t.get("releases", [])
                    if r.get("status") == "completed" and r.get("versionCodes")]
        if not live:
            raise PlayError(0, "ما في أي نسخة منشورة عشان أنسخها لمسارات الاختبار.")
        src = max(live, key=lambda r: max(int(v) for v in r["versionCodes"]))
        top = max(int(v) for v in src["versionCodes"])
        for t in tracks:
            if t["track"] == "production":
                continue
            before = t.get("releases", [])
            if not before:
                continue  # never touch an empty track (e.g. would open an open test to the public)
            codes = [int(v) for r in before for v in r.get("versionCodes", [])]
            if before and all(r.get("status") == "completed" for r in before) and codes and min(codes) >= top:
                continue  # already current
            rel = release_body(src["versionCodes"], "completed", None, src.get("releaseNotes"), src.get("name"))
            e.put(f"tracks/{quote(t['track'], safe='')}", {"track": t["track"], "releases": [rel]})
            changed.append({"track": t["track"], "before": [fmt_release(r) for r in before]})
        if changed:
            e.commit()
        else:
            e.abandon()
    except Exception:
        e.abandon()
        raise
    entry.update({"aligned_to": src["versionCodes"], "changed": changed})
    if not changed:
        say("- كل مسارات الاختبار عليها أحدث نسخة أصلًا. ما غيّرت حاجة.")
    for c in changed:
        say(f"- **{TRACK_AR.get(c['track'], c['track'])}:** بقت النسخة {','.join(src['versionCodes'])} (كانت: {' ؛ '.join(c['before']) or 'فاضي'})")


def cmd_signing(s, app, entry, a):
    """Read-only: SHA-1/SHA-256 of the key Google signs the app with (Play App Signing).
    Takes the version code from --text, else the newest one on any track."""
    import subprocess, tempfile, re as _re
    vc = (a.text or "").strip()
    if not vc:
        e = Edit(s, app["package"])
        try:
            tracks = e.get("tracks").get("tracks", [])
        finally:
            e.abandon()
        codes = [int(c) for t in tracks for r in t.get("releases", []) for c in r.get("versionCodes", [])]
        if not codes:
            raise PlayError(0, "ما في أي نسخة مرفوعة عشان أقرأ منها شهادة التوقيع.")
        vc = str(max(codes))
    base = f"{API}/{app['package']}/generatedApks/{vc}"
    sets = call(s, "GET", base).get("generatedApks", [])
    if not sets:
        raise PlayError(0, f"جوجل لسه ما جهّز ملفات النسخة {vc}. جرّب بعد شوية.")
    out = []
    for g in sets:
        item = {"certificateSha256Hash": g.get("certificateSha256Hash", "")}
        uni = (g.get("generatedUniversalApk") or {}).get("downloadId")
        if not uni:  # any Google-signed split carries the same certificate
            for sp in g.get("generatedSplitApks", []) or []:
                if sp.get("downloadId"):
                    uni = sp["downloadId"]
                    break
        if not uni:
            for sa in g.get("generatedStandaloneApks", []) or []:
                if sa.get("downloadId"):
                    uni = sa["downloadId"]
                    break
        item["keys"] = sorted(g.keys())
        if uni:
            r = s.request("GET", f"{base}/downloads/{uni}:download?alt=media", timeout=600)
            if r.status_code < 400:
                with tempfile.NamedTemporaryFile(suffix=".apk", delete=False) as f:
                    f.write(r.content)
                    path = f.name
                signer = sorted(glob.glob(os.path.join(os.environ.get("ANDROID_HOME", "/usr/local/lib/android/sdk"),
                                                       "build-tools", "*", "apksigner")))
                if signer:  # Google signs with APK Signature Scheme v2/v3, which keytool can't read
                    txt = subprocess.run([signer[-1], "verify", "--print-certs", path],
                                         capture_output=True, text=True).stdout
                    item["signers"] = len(_re.findall(r"certificate SHA-256 digest", txt))
                    say("```\n" + "\n".join(l for l in txt.splitlines() if "digest" in l or "Signer" in l or "DN" in l)[:1500] + "\n```")
                    for k, label in (("SHA1", "SHA-1"), ("SHA256", "SHA-256")):
                        main = "\n".join(l for l in txt.splitlines() if "Hybrid" not in l)  # the key current devices check
                        m = _re.search(r"certificate " + label + r" digest:\s*([0-9a-f]+)", main) or \
                            _re.search(r"certificate " + label + r" digest:\s*([0-9a-f]+)", txt)
                        if m:
                            h = m.group(1).upper()
                            item[k] = ":".join(h[i:i + 2] for i in range(0, len(h), 2))
                else:
                    item["apksigner"] = "missing"
            else:
                item["download_error"] = r.status_code
        out.append(item)
    entry.update({"version_code": vc, "signing": out})
    for it in out:
        say(f"- SHA-1: `{it.get('SHA1', 'ما قدرت أقراها')}`")
        say(f"- SHA-256: `{it.get('SHA256', it.get('certificateSha256Hash', ''))}`")


def cmd_contact(s, app, entry, a):
    import re
    email = (a.text or "").strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-zA-Z]{2,}", email):
        raise PlayError(0, f"الإيميل '{email}' ما صحيح.")
    e = Edit(s, app["package"])
    try:
        old = e.get("details").get("contactEmail")
        call(s, "PATCH", f"{e.base}/details", json={"contactEmail": email})
        e.commit()
    except Exception:
        e.abandon()
        raise
    entry.update({"contact_email_before": old, "contact_email": email})
    say(f"- إيميل التواصل في المتجر بقى `{email}` (كان `{old}`)")


def cmd_testers(s, app, entry, a):
    """Show the Google Groups on a testing track; with --text, add that group to it."""
    import re
    group = (a.text or "").strip().lower()
    if group and not re.fullmatch(r"[a-z0-9._-]+@(googlegroups\.com|[a-z0-9.-]+\.[a-z]{2,})", group):
        raise PlayError(0, f"عنوان القروب '{group}' ما صحيح.")
    track = a.track or "alpha"
    e = Edit(s, app["package"])
    try:
        names = [t["track"] for t in e.get("tracks").get("tracks", [])]
        try:
            cur = e.get(f"testers/{track}")
        except PlayError as err:
            raise PlayError(err.status, f"مسار '{track}' (المسارات الموجودة: {', '.join(names)}): {err.message}")
        groups = list(cur.get("googleGroups", []))
        entry.update({"track": track, "tracks_available": names, "google_groups_before": list(groups)})
        if group and group not in groups:
            groups.append(group)
            try:
                e.put(f"testers/{track}", {"googleGroups": groups})
            except PlayError as err:
                if "upgraded to use open or closed testing" in err.message:
                    raise PlayError(err.status, "جوجل ما بتسمح بتعديل مختبري المسار ده من الـ API. أضف القروب من Play Console: الاختبار المغلق > المسار > المختبِرون > مجموعات Google.")
                raise
            e.commit()
            entry["added"] = group
        else:
            e.abandon()
    except Exception:
        e.abandon()
        raise
    entry["google_groups"] = groups
    entry["opt_in_url"] = f"https://play.google.com/apps/testing/{app['package']}"
    say(f"- المسار `{track}`: قروبات المختبرين {', '.join(groups) or 'ما في'}")
    if entry.get("added"):
        say(f"- اتضاف القروب `{group}`")
    say(f"- رابط الانضمام للاختبار: {entry['opt_in_url']}")


def read_txt(p):
    return p.read_text(encoding="utf-8").strip() if p.exists() else None


def cmd_listing(s, app, entry, a):
    root = pathlib.Path(a.dir)
    if not root.is_dir():  # apps whose repo is private keep their store files here, under store/<alias>/play
        root = ROOT / "store" / app["alias"] / "play"
    langs = sorted(d for d in root.iterdir() if d.is_dir()) if root.is_dir() else []
    if not langs:
        raise PlayError(0, f"ما لقيت مجلدات لغات في {a.dir} (مثلاً ar و en-US).")
    e = Edit(s, app["package"])
    done = []
    try:
        for d in langs:
            lang = d.name
            body = {"language": lang}
            for key, fname, limit in (("title", "title.txt", 30), ("shortDescription", "short_description.txt", 80),
                                      ("fullDescription", "full_description.txt", 4000)):
                v = read_txt(d / fname)
                if v is not None:
                    if len(v) > limit:
                        raise PlayError(0, f"{lang}/{fname} أطول من {limit} حرف ({len(v)}).")
                    body[key] = v
            if len(body) > 1:
                # PATCH keeps the fields that have no file (for example the title) as they are on Play
                e.patch(f"listings/{lang}", body)
            imgs = []
            img_root = d / "images"
            for itype in IMAGE_TYPES:
                single = sorted(img_root.glob(f"{itype}.png")) + sorted(img_root.glob(f"{itype}.jpg"))
                many = sorted((img_root / itype).glob("*.png")) + sorted((img_root / itype).glob("*.jpg"))
                files = single or many
                if not files:
                    continue
                call(s, "DELETE", f"{e.base}/listings/{lang}/{itype}", ok_empty=True)
                for fp in files:
                    ctype = "image/png" if fp.suffix == ".png" else "image/jpeg"
                    call(s, "POST", f"{UPLOAD}/{app['package']}/edits/{e.id}/listings/{lang}/{itype}?uploadType=media",
                         data=fp.read_bytes(), headers={"Content-Type": ctype})
                imgs.append(f"{itype}×{len(files)}")
            done.append({"language": lang, "fields": [k for k in body if k != "language"], "images": imgs})
        e.commit()
    except Exception:
        e.abandon()
        raise
    entry["listing"] = done
    for x in done:
        say(f"- **{x['language']}:** {', '.join(x['fields']) or '-'}" + (f" | صور: {', '.join(x['images'])}" if x["images"] else ""))


def _ts(c):
    sec = (c.get("lastModified") or {}).get("seconds")
    return dt.datetime.fromtimestamp(int(sec), dt.timezone.utc).strftime("%Y-%m-%d") if sec else "-"


def cmd_subs(s, app, entry):
    """read-only: subscriptions, their base plans, state, billing period and the US price"""
    pkg = app["package"]
    data = call(s, "GET", f"{API}/{pkg}/subscriptions?pageSize=100", ok_empty=True) or {}
    out = []
    for sub in data.get("subscriptions", []):
        item = {"productId": sub.get("productId"), "basePlans": []}
        titles = [l.get("title") for l in sub.get("listings", [])]
        item["titles"] = titles
        for bp in sub.get("basePlans", []):
            ar = bp.get("autoRenewingBasePlanType") or {}
            pp = bp.get("prepaidBasePlanType") or {}
            regs = bp.get("regionalConfigs", [])
            us = next((r for r in regs if r.get("regionCode") == "US"), None)
            price = ""
            if us and us.get("price"):
                pr = us["price"]
                price = f"{pr.get('units', '0')}.{str(pr.get('nanos', 0) // 10**7).zfill(2)} {pr.get('currencyCode', '')}"
            item["basePlans"].append({"basePlanId": bp.get("basePlanId"), "state": bp.get("state"),
                                      "period": ar.get("billingPeriodDuration") or pp.get("billingPeriodDuration"),
                                      "us": price, "regions": len(regs), "region_codes": sorted(r.get("regionCode") for r in regs),
                                      "other_regions": bool(bp.get("otherRegionsConfig")),
                                      "offers": None})
        out.append(item)
    entry["subscriptions"] = out
    say("#### الاشتراكات")
    if not out:
        say("- ما في اشتراكات.")
    for it in out:
        say(f"- **{it['productId']}** ({', '.join(t for t in it['titles'] if t)})")
        for bp in it["basePlans"]:
            say(f"  - {bp['basePlanId']}: {bp['state']} · {bp['period']} · US {bp['us'] or '-'} · {bp['regions']} منطقة")


def cmd_subcreate(s, app, entry, a):
    """create subscriptions with a monthly and a yearly base plan, prices converted by Google from USD.
    --text "productId|monthlyUSD|yearlyUSD|title[|trialDays];..."  --name TEMPLATE_PRODUCT_ID (optional)
    With no template (an app with no subscription yet) every region that Google offers is used.
    trialDays > 0 adds a free-trial offer for new subscribers on the yearly plan.
    Never touches an existing product: one that exists is skipped."""
    import re
    pkg = app["package"]
    tpl_id = a.name or ""
    existing = {x.get("productId"): x for x in (call(s, "GET", f"{API}/{pkg}/subscriptions?pageSize=100", ok_empty=True) or {}).get("subscriptions", [])}
    tpl = existing.get(tpl_id) if tpl_id else next(iter(existing.values()), None)
    tbp = None
    if tpl:
        tbp = next((b for b in tpl.get("basePlans", []) if (b.get("autoRenewingBasePlanType") or {}).get("billingPeriodDuration") == "P1M"), tpl["basePlans"][0])
    VER = [(tpl.get("regionsVersion") or {}).get("version", "2022/02") if tpl else "2022/02"]
    lang = None
    if tpl and tpl.get("listings"):
        lang = tpl["listings"][0].get("languageCode")
    if not lang:
        e = Edit(s, pkg)
        try:
            lang = (e.get("details") or {}).get("defaultLanguage") or "en-US"
        finally:
            e.abandon()
    done = []

    def convert(usd):
        units, _, frac = f"{usd:.2f}".partition(".")
        r = call(s, "POST", f"{API}/{pkg}/pricing:convertRegionPrices", json={"price": {"currencyCode": "USD", "units": units, "nanos": int(frac) * 10**7}})
        if (r.get("regionVersion") or {}).get("version"):
            VER[0] = r["regionVersion"]["version"]  # the prices are in this version's currencies
        return r.get("convertedRegionPrices", {}), r.get("convertedOtherRegionsPrice", {})

    def base_plan(bp_id, period, usd):
        conv, other = convert(usd)
        if tbp:
            ar = dict(tbp.get("autoRenewingBasePlanType") or {})
            regions = [r["regionCode"] for r in tbp.get("regionalConfigs", [])]
        else:
            ar = {"legacyCompatible": True} if period == "P1M" else {}
            regions = sorted(conv)
        ar["billingPeriodDuration"] = period
        if period != "P1M":  # Google allows only one legacy-compatible base plan per subscription
            ar.pop("legacyCompatible", None)
            ar.pop("legacyCompatibleSubscriptionOfferId", None)
        regs = [{"regionCode": rc, "newSubscriberAvailability": True, "price": conv[rc]["price"]} for rc in regions if rc in conv]
        bp = {"basePlanId": bp_id, "autoRenewingBasePlanType": ar, "regionalConfigs": regs}
        if other and (not tbp or tbp.get("otherRegionsConfig")):
            bp["otherRegionsConfig"] = {"usdPrice": other.get("usdPrice"), "eurPrice": other.get("eurPrice"), "newSubscriberAvailability": True}
        return bp

    def trial_offer(pid, bp, days):
        oid = f"trial{days}d"
        regions = [r["regionCode"] for r in bp["regionalConfigs"]]
        phase = {"recurrenceCount": 1, "duration": f"P{days}D",
                 "regionalConfigs": [{"regionCode": rc, "free": {}} for rc in regions]}
        body = {"packageName": pkg, "productId": pid, "basePlanId": bp["basePlanId"], "offerId": oid,
                "phases": [phase],
                "targeting": {"acquisitionRule": {"scope": {"thisSubscription": {}}}},
                "regionalConfigs": [{"regionCode": rc, "newSubscriberAvailability": True} for rc in regions]}
        if bp.get("otherRegionsConfig"):
            phase["otherRegionsConfig"] = {"free": {}}
            body["otherRegionsConfig"] = {"otherRegionsNewSubscriberAvailability": True}
        base = f"{API}/{pkg}/subscriptions/{pid}/basePlans/{bp['basePlanId']}/offers"
        call(s, "POST", f"{base}?offerId={oid}&regionsVersion.version={VER[0]}", json=body)
        call(s, "POST", f"{base}/{oid}:activate", json={})
        return oid

    for spec in [x for x in (a.text or "").split(";") if x.strip()]:
        parts = [t.strip() for t in spec.split("|")]
        pid, m, y, title = parts[:4]
        trial = int(parts[4]) if len(parts) > 4 and parts[4] else 0
        if pid in existing:
            done.append({"productId": pid, "result": "موجود من قبل، ما اتلمس"})
            say(f"- **{pid}:** موجود من قبل، ما اتلمس")
            continue
        body = {"packageName": pkg, "productId": pid,
                "listings": [{"languageCode": lang, "title": title}],
                "basePlans": [base_plan("monthly", "P1M", float(m)), base_plan("yearly", "P1Y", float(y))]}
        if tpl and tpl.get("taxAndComplianceSettings"):
            body["taxAndComplianceSettings"] = tpl["taxAndComplianceSettings"]
        clamped = []
        for _try in range(40):  # a converted price outside a country's Play range is set to that limit
            try:
                call(s, "POST", f"{API}/{pkg}/subscriptions?productId={pid}&regionsVersion.version={VER[0]}", json=body)
                break
            except PlayError as e:
                mm = re.search(r"(\w+): Price for ([A-Z]{2}) must be between (.+?) and (.+?), found (.+?)(?:\.|$)", e.message)
                if not mm:
                    raise
                bp_id, rc, lo, hi = mm.group(1), mm.group(2), mm.group(3), mm.group(4)
                num = lambda t: float(re.sub(r"[^0-9.]", "", t.replace(",", "")) or 0)
                found = num(mm.group(5))
                lim = hi if found > num(hi) else lo
                digits = re.sub(r"[^0-9.]", "", lim.replace(",", ""))
                units, _, frac = digits.partition(".")
                for bp in body["basePlans"]:
                    if bp["basePlanId"] != bp_id:
                        continue
                    for rcfg in bp["regionalConfigs"]:
                        if rcfg["regionCode"] == rc:
                            rcfg["price"] = {"currencyCode": rcfg["price"]["currencyCode"], "units": units or "0", "nanos": int((frac + "000000000")[:9]) if frac else 0}
                clamped.append(f"{bp_id}:{rc}={lim}")
        else:
            raise PlayError(0, "أسعار كتير خارج الحدود")
        states = []
        for bp_id in ("monthly", "yearly"):
            call(s, "POST", f"{API}/{pkg}/subscriptions/{pid}/basePlans/{bp_id}:activate", json={})
            states.append(bp_id + ":ACTIVE")
        offer, offer_err = None, None
        if trial > 0:
            try:
                offer = trial_offer(pid, body["basePlans"][1], trial)
            except PlayError as e:
                offer_err = e.message[:300]
        n = len(body["basePlans"][0]["regionalConfigs"])
        done.append({"productId": pid, "result": "اتعمل", "monthly_usd": m, "yearly_usd": y, "regions": n, "states": states,
                     "clamped": clamped, "trial_offer": offer, "trial_error": offer_err, "language": lang})
        say(f"- **{pid}** ({title}): اتعمل وفعّال · شهري {m}$ · سنوي {y}$ · {n} منطقة"
            + (f" · تجربة مجانية {trial} يوم على السنوي" if offer else "")
            + (f" · التجربة ما اتعملت: {offer_err}" if offer_err else ""))
    entry["created"] = done


def cmd_details(s, app, entry):
    e = Edit(s, app["package"])
    try:
        det = e.get("details")
        lst = e.get("listings").get("listings", [])
        imgs = {}
        for l in lst:
            for itype in ("phoneScreenshots", "featureGraphic", "icon"):
                r = e.get(f"listings/{l['language']}/{itype}")
                imgs.setdefault(l["language"], {})[itype] = len((r or {}).get("images", []))
    finally:
        e.abandon()
    entry["details"] = det
    entry["listings"] = lst
    entry["images"] = imgs
    say("#### بيانات المتجر")
    say(f"- **اللغة الأساسية:** {det.get('defaultLanguage', '-')}")
    for l in lst:
        lang = l["language"]
        say(f"- **{lang}:** {l.get('title', '')} | صور الهاتف: {imgs.get(lang, {}).get('phoneScreenshots', 0)}")


def cmd_reviews(s, app, entry):
    data = call(s, "GET", f"{API}/{app['package']}/reviews?maxResults=100")
    out = []
    for rv in data.get("reviews", []):
        user = next((c["userComment"] for c in rv.get("comments", []) if "userComment" in c), {})
        dev = next((c["developerComment"] for c in rv.get("comments", []) if "developerComment" in c), None)
        out.append({  # authorName and device are left out on purpose (public logs)
            "id": rv.get("reviewId"), "stars": user.get("starRating"), "lang": user.get("reviewerLanguage"),
            "version": user.get("appVersionName"), "date": _ts(user),
            "text": (user.get("text") or "").strip(), "replied": bool(dev),
        })
    out.sort(key=lambda r: r["date"], reverse=True)
    entry["reviews"] = out
    say("#### التقييمات (آخر أسبوع تقريبًا)")
    if not out:
        say("- ما في تقييمات مكتوبة جديدة.")
        return
    stars = [r["stars"] for r in out if r["stars"]]
    if stars:
        say(f"- العدد {len(out)}، المتوسط {sum(stars) / len(stars):.1f} نجوم، بدون رد: {sum(1 for r in out if not r['replied'])}")
    for r in out[:30]:
        mark = "✓ اتردّ عليه" if r["replied"] else "بدون رد"
        txt = r["text"].replace("\n", " ")[:300]
        say(f"  - {'★' * (r['stars'] or 0)} | {r['date']} | {mark} | id `{r['id']}`: {txt}")


def cmd_reply(s, app, entry, a):
    if not a.review_id or not a.text:
        raise PlayError(0, "لازم رقم التقييم ونص الرد.")
    if len(a.text) > 350:
        raise PlayError(0, f"الرد أطول من 350 حرف ({len(a.text)}).")
    call(s, "POST", f"{API}/{app['package']}/reviews/{a.review_id}:reply", json={"replyText": a.text})
    entry["replied"] = a.review_id
    say(f"- اتنشر الرد على التقييم `{a.review_id}`.")


def _metric_set(s, pkg, name, metrics):
    url = f"{REP}/apps/{pkg}/{name}"
    meta = call(s, "GET", url)
    fresh = [f for f in meta.get("freshnessInfo", {}).get("freshnesses", []) if f.get("aggregationPeriod") == "DAILY"]
    if not fresh:
        return []
    end = fresh[0]["latestEndTime"]
    tz = end.get("timeZone", {"id": "America/Los_Angeles"})
    end_d = dt.date(end["year"], end["month"], end["day"])
    start_d = end_d - dt.timedelta(days=7)
    body = {"timelineSpec": {"aggregationPeriod": "DAILY",
                             "startTime": {"year": start_d.year, "month": start_d.month, "day": start_d.day, "timeZone": tz},
                             "endTime": {"year": end_d.year, "month": end_d.month, "day": end_d.day, "timeZone": tz}},
            "metrics": metrics}
    rows = call(s, "POST", f"{url}:query", json=body).get("rows", [])
    out = []
    for r in rows:
        st = r.get("startTime", {})
        vals = {m["metric"]: float(m.get("decimalValue", {}).get("value", "nan")) for m in r.get("metrics", [])
                if "decimalValue" in m}
        out.append({"day": f"{st.get('year')}-{st.get('month'):02d}-{st.get('day'):02d}" if st.get("year") else "-", **vals})
    return out


def cmd_vitals(s, app, entry):
    say("#### الأعطال والتجمّد (آخر 7 أيام متاحة)")
    res = {}
    for key, name, metrics, label, bad in (
            ("crash", "crashRateMetricSet", ["crashRate", "userPerceivedCrashRate", "distinctUsers"], "نسبة الأعطال", 0.0109),
            ("anr", "anrRateMetricSet", ["anrRate", "userPerceivedAnrRate", "distinctUsers"], "نسبة التجمّد (ANR)", 0.0047)):
        try:
            rows = _metric_set(s, app["package"], name, metrics)
        except PlayError as e:
            res[key] = {"error": e.message}
            say(f"- {label}: ما قدرت أقراها ({e.message[:160]}) {hint_for(e.message)}")
            continue
        res[key] = rows
        if not rows:
            say(f"- {label}: ما في بيانات كفاية (جوجل ما بتعرض الأرقام لو المستخدمين قلال).")
            continue
        main = metrics[1]  # user-perceived rate, the one Google judges by
        vals = [r.get(main, r.get(metrics[0])) for r in rows if main in r or metrics[0] in r]
        avg = sum(vals) / len(vals) if vals else 0
        warn = " ⚠️ فوق حد جوجل للسلوك السيئ" if avg > bad else ""
        users = rows[-1].get("distinctUsers")
        say(f"- {label}: متوسط {avg * 100:.2f}% (حد جوجل {bad * 100:.2f}%){warn}"
            + (f"، مستخدمين في آخر يوم: {int(users)}" if users == users and users is not None else ""))
    try:
        an = call(s, "GET", f"{REP}/apps/{app['package']}/anomalies?pageSize=20").get("anomalies", [])
        res["anomalies"] = an
        if an:
            say(f"- تنبيهات جوجل على الأرقام (anomalies): {len(an)}")
            for x in an[:10]:
                say(f"  - {x.get('metricSet', '').rsplit('/', 1)[-1]} | {json.dumps(x.get('metric', {}), ensure_ascii=False)[:160]}")
    except PlayError as e:
        res["anomalies"] = {"error": e.message}
    entry["vitals"] = res


def cmd_apps(s):
    found, token = [], ""
    while True:
        url = f"{REP}/apps:search?pageSize=100" + (f"&pageToken={token}" if token else "")
        data = call(s, "GET", url)
        for a in data.get("apps", []):
            found.append({"package": a.get("packageName"), "name": a.get("displayName")})
        token = data.get("nextPageToken")
        if not token:
            break
    OUT["visible_apps"] = found
    say(f"#### التطبيقات اللي حساب الخدمة شايفها ({len(found)})")
    for a in found:
        say(f"- {a['name']} (`{a['package']}`)")
    if not found:
        say("- ولا تطبيق. الدعوة في Play Console ممكن لسه ما اتفعّلت (بتاخد دقائق).")


def _avg_rate(rows, keys):
    vals = [next((r[k] for k in keys if k in r), None) for r in rows or []]
    vals = [v for v in vals if v is not None and v == v]
    return sum(vals) / len(vals) if vals else None


def compact_report(entry):
    """One line per app; detail lines only when something needs attention."""
    flags, details = [], []
    tracks = {t["track"]: t["releases"] for t in entry.get("tracks", [])}
    prod = [r for r in tracks.get("production", []) if r.get("versionCodes")]
    live = [r for r in prod if r.get("status") in ("completed", "inProgress")]
    top = max((int(v) for r in live for v in r["versionCodes"]), default=None)
    parts = [f"الإنتاج {live[-1].get('name') or top}" if live else "ما منشور في الإنتاج"]
    for r in prod:
        if r.get("status") == "inProgress":
            parts.append(f"طرح {round(r.get('userFraction', 0) * 100)}%")
        if r.get("status") == "halted":
            flags.append("إصدار إنتاج موقوف")
    if top is not None:
        old = sorted({t for t, rels in tracks.items() if t != "production" for r in rels
                      if r.get("status") in ("completed", "inProgress", "halted")
                      for v in r.get("versionCodes", []) if int(v) < top})
        if old:
            flags.append("نسخ قديمة في مسارات الاختبار (" + "، ".join(TRACK_AR.get(t, t.strip()) for t in old)
                         + ") ممكن تجيب تحذير سياسة")
    revs = entry.get("reviews", [])
    unrep = [r for r in revs if not r["replied"]]
    if revs:
        parts.append(f"تقييمات جديدة {len(revs)}" + (f" ({len(unrep)} بدون رد)" if unrep else ""))
    bad = [r for r in unrep if (r["stars"] or 5) <= 3]
    for r in bad[:5]:
        details.append(f"{'★' * (r['stars'] or 0)} `{r['id']}`: {r['text'].replace(chr(10), ' ')[:200]}")
    v = entry.get("vitals") or {}
    crash = _avg_rate(v.get("crash") if isinstance(v.get("crash"), list) else [], ["userPerceivedCrashRate", "crashRate"])
    anr = _avg_rate(v.get("anr") if isinstance(v.get("anr"), list) else [], ["userPerceivedAnrRate", "anrRate"])
    if crash is not None:
        parts.append(f"أعطال {crash * 100:.2f}%")
        if crash > 0.0109:
            flags.append(f"الأعطال {crash * 100:.2f}% فوق حد جوجل 1.09%")
    if anr is not None:
        parts.append(f"تجمّد {anr * 100:.2f}%")
        if anr > 0.0047:
            flags.append(f"التجمّد {anr * 100:.2f}% فوق حد جوجل 0.47%")
    if isinstance(v.get("anomalies"), list) and v["anomalies"]:
        flags.append(f"جوجل رصدت {len(v['anomalies'])} تغيّر غير طبيعي في الأرقام")
    for err in entry.get("errors", []):
        h = hint_for(err)
        flags.append(h or err[:160])
    entry["flags"] = flags
    entry["attention"] = bool(flags or bad)
    icon = "⚠️ " if entry["attention"] else ""
    say(f"- {icon}**{entry['name']}:** " + " | ".join(parts))
    for f in flags:
        say(f"  - {f}")
    for d in details:
        say(f"  - {d}")


# ---------------------------------------------------------------- main

def run_for_app(s, cmd, app, a):
    entry = {"alias": app["alias"], "package": app["package"], "name": app.get("name", app["alias"])}
    OUT["apps"].append(entry)
    say(f"### {entry['name']} (`{app['package']}`)")  # removed again by the compact report
    try:
        if cmd == "status":
            cmd_status(s, app, entry)
        elif cmd == "upload":
            cmd_upload(s, app, entry, a)
        elif cmd == "promote":
            cmd_promote(s, app, entry, a)
        elif cmd == "listing":
            cmd_listing(s, app, entry, a)
        elif cmd == "align":
            cmd_align(s, app, entry, a)
        elif cmd == "contact":
            cmd_contact(s, app, entry, a)
        elif cmd == "testers":
            cmd_testers(s, app, entry, a)
        elif cmd == "signing":
            cmd_signing(s, app, entry, a)
        elif cmd == "subs":
            cmd_subs(s, app, entry)
        elif cmd == "subcreate":
            cmd_subcreate(s, app, entry, a)
        elif cmd == "reviews":
            cmd_reviews(s, app, entry)
        elif cmd == "reply":
            cmd_reply(s, app, entry, a)
        elif cmd == "vitals":
            cmd_vitals(s, app, entry)
        elif cmd == "details":
            cmd_details(s, app, entry)
        elif cmd == "audit":
            mark = len(MD)
            for fn in (cmd_status, cmd_details, cmd_reviews, cmd_vitals):
                try:
                    fn(s, app, entry)
                except PlayError as e:
                    entry.setdefault("errors", []).append(f"{fn.__name__}: {e.message}")
            del MD[mark:]
            say("- (التفاصيل في سطر PLAY_AGENT_JSON)")
        elif cmd == "report":
            mark = len(MD)
            for fn in (cmd_status, cmd_reviews, cmd_vitals):
                try:
                    fn(s, app, entry)
                except PlayError as e:
                    entry.setdefault("errors", []).append(e.message)
                    low = e.message.lower()
                    if "not found" in low or "permission" in low or "invalid_grant" in low:
                        break  # the next parts would fail the same way
            del MD[mark - 1:]  # drop the long sections and the app header; write the compact form
            compact_report(entry)
        entry["ok"] = not entry.get("errors")
    except PlayError as e:
        entry["ok"] = False
        entry["error"] = e.message
        OUT["ok"] = False
        say(f"- **ما نجح:** {e.message[:300]}")
        h = hint_for(e.message)
        if h:
            say(f"- **السبب الغالب:** {h}")
    if cmd != "report":
        say("")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["resolve", "status", "upload", "promote", "listing", "reviews", "reply",
                                       "vitals", "report", "apps", "align", "details", "audit", "contact", "testers", "signing", "subs", "subcreate"])
    p.add_argument("--app", default="")
    p.add_argument("--aab", default="dist")
    p.add_argument("--track", default="internal")  # standard track or a custom closed-testing track name
    p.add_argument("--from-track", default="internal")
    p.add_argument("--release-status", default="completed", choices=["completed", "draft"])
    p.add_argument("--rollout", type=float, default=100)
    p.add_argument("--notes-ar", default="")
    p.add_argument("--notes-en", default="")
    p.add_argument("--name", default="")
    p.add_argument("--dir", default="app-src/store/play")
    p.add_argument("--review-id", default="")
    p.add_argument("--text", default="")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    OUT["command"] = a.command

    if a.command == "resolve":
        app = resolve(a.app)
        print(f"package={app['package']}")
        print(f"repo={app.get('repo', '')}")
        return

    if not 0 < a.rollout <= 100:
        OUT["ok"] = False
        say("نسبة النشر لازم تكون بين 1 و 100.")
        finish(1)

    say(f"## Play Agent: {a.command}" + (" (تجربة بدون اتصال)" if a.dry_run else ""))
    try:
        s = make_session(a.dry_run)
        if a.command == "apps":
            cmd_apps(s)
            finish(0)
        if a.app:
            targets = [resolve(a.app)]
        elif a.command in ("report", "audit"):
            targets = [dict(v, alias=k) for k, v in load_apps().items() if v.get("report", True)]
        else:
            raise PlayError(0, "حدد التطبيق (app).")
    except PlayError as e:
        OUT["ok"] = False
        OUT["error"] = e.message
        say(f"**ما نجح:** {e.message} {hint_for(e.message)}")
        finish(0 if a.command == "report" else 1)

    if not targets:
        say("- ما في تطبيقات مفعّل ليها التقرير في apps.json.")
    for app in targets:
        run_for_app(s, a.command, app, a)
    if a.command == "report":
        n = sum(1 for x in OUT["apps"] if x.get("attention"))
        OUT["attention_count"] = n
        MD.insert(1, f"{len(OUT['apps'])} تطبيق، {n} محتاج انتباه." if n else f"{len(OUT['apps'])} تطبيق، كلها تمام.")
    if a.dry_run:
        OUT["dry_run_calls"] = len(s.calls)
    # A report always exits 0 so the daily run stays green; real actions fail loudly.
    finish(0 if (OUT["ok"] or a.command == "report") else 1)


if __name__ == "__main__":
    main()
