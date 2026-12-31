# app/export_reports.py
"""
CSV and PDF downloads for the Security Findings and Resource Inventory pages.

Same visual language as every other CloudOps PDF (app/pdf_kit.py), one section per account. Resource ids are never
truncated: Azure ids run past 200 characters and a report that cuts them off cannot be acted on, so the id columns wrap.
Pure builders (rows in, bytes out): no database, no cloud calls.
"""
import json
from datetime import datetime, timezone

from fpdf.enums import WrapMode
from fpdf.fonts import FontFace

from app import pdf_kit as kit
from app.environment_governance import csv_text
from app.report_names import slug

PDF_MAX_ROWS = 2000
PROVIDERS = {"aws": "AWS", "azure": "Azure", "gcp": "GCP", "onprem": "On-Prem"}
CHECK_LABELS = {
    "s3_bucket_public": "Public S3 bucket",
    "sg_open_to_world": "Security group open to internet",
    "ebs_unencrypted": "Unencrypted EBS volume",
    "ebs_unattached": "Unattached EBS volume (billed, idle)",
    "iam_user_no_mfa": "IAM user without MFA",
    "iam_stale_access_key": "Stale IAM access key",
    "azure_nsg_open_to_world": "NSG open to internet",
    "azure_storage_public_access": "Storage account allows public blob access",
    "azure_storage_insecure_transport": "Storage account allows unencrypted (HTTP) access",
    "gcp_firewall_open_to_world": "Firewall rule open to internet",
    "gcp_gcs_bucket_public": "Public GCS bucket",
}
_SEV_COLORS = {"HIGH": (214, 62, 62), "MEDIUM": (196, 130, 30), "LOW": (110, 124, 150)}
_HIDDEN_TAGS = {"lock_token", "acl_metric_name", "waf_rules", "cw_extra_dims"}


def stamp(value) -> str:
    """DB timestamps are naive UTC."""
    return value.strftime("%Y-%m-%d %H:%M UTC") if isinstance(value, datetime) else str(value or "")


def tag_text(raw) -> str:
    """'key=value; key=value' from the stored tags JSON, without CloudOps' internal bookkeeping keys."""
    try:
        tags = json.loads(raw) if isinstance(raw, (str, bytes)) else (raw or {})
    except ValueError:
        return ""
    if not isinstance(tags, dict):
        return ""
    return "; ".join(f"{k}={v}" for k, v in sorted(tags.items())
                     if k not in _HIDDEN_TAGS and not str(k).startswith("_") and isinstance(v, (str, int, float)) and v != "")


def export_filename(kind: str, scope: str, ext: str) -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return "-".join(p for p in ("CloudOps", kind, "Report", slug(scope, 36), today) if p) + f".{ext}"


def _short_name(resource_id: str) -> str:
    return str(resource_id or "").rstrip("/").split("/")[-1]


FINDING_HEADER = ["account", "provider", "severity", "finding", "resource_name", "resource_id", "region", "status",
                  "first_seen", "last_seen", "resolved_at", "description"]


def findings_csv(rows) -> str:
    return csv_text(FINDING_HEADER, [[
        r.get("account_name"), PROVIDERS.get(r.get("account_provider"), r.get("account_provider")), r.get("severity"),
        CHECK_LABELS.get(r.get("check_id"), r.get("check_id")), _short_name(r.get("resource_id")), r.get("resource_id"),
        r.get("region") or "", r.get("status"), stamp(r.get("first_seen_at")), stamp(r.get("last_seen_at")),
        stamp(r.get("resolved_at")), r.get("description"),
    ] for r in rows])


INVENTORY_HEADER = ["account", "provider", "region", "type", "name", "resource_id", "state", "environment",
                    "open_alerts", "open_security_findings", "last_seen", "tags"]


def inventory_csv(rows) -> str:
    return csv_text(INVENTORY_HEADER, [[
        r.get("account_name"), PROVIDERS.get(r.get("provider"), r.get("provider")), r.get("region") or "",
        r.get("resource_type"), r.get("name") or "", r.get("resource_id"), r.get("instance_state") or "",
        r.get("environment") or "", r.get("open_alerts", 0), r.get("open_findings", 0), stamp(r.get("last_seen_at")),
        tag_text(r.get("tags")),
    ] for r in rows])


def _wrap_table(pdf, headers, widths, rows):
    """A table whose cells wrap (long ids break mid-word) and whose header repeats on every page."""
    pdf.set_font("Helvetica", "", 8)
    pdf.set_text_color(*kit.INK)
    pdf.set_draw_color(*kit.BORDER)
    head = FontFace(emphasis="BOLD", size_pt=7.5, color=kit.WHITE, fill_color=kit.NAVY)
    with pdf.table(col_widths=widths, width=sum(widths), line_height=4.2, padding=(1.0, 1.4), align="LEFT",
                   text_align="LEFT", headings_style=head, borders_layout="HORIZONTAL_LINES",
                   wrapmode=WrapMode.CHAR) as table:
        row = table.row()
        for h in headers:
            row.cell(h.upper())
        for values in rows:
            row = table.row()
            for v in values:
                if isinstance(v, tuple):          # (text, colour): a severity word in bold colour
                    row.cell(kit.latin1_safe(v[0]), style=FontFace(emphasis="BOLD", color=v[1]))
                else:
                    row.cell(kit.latin1_safe(v))
    pdf.ln(3)


def _landscape(*, band_subtitle, band_right, title):
    pdf = kit.BrandedPDF(orientation="L", format="A4")
    pdf.band_subtitle, pdf.band_right, pdf.footer_ref = band_subtitle, band_right, ""
    pdf.alias_nb_pages()
    pdf.set_margins(kit.MARGIN, kit.MARGIN, kit.MARGIN)
    pdf.set_auto_page_break(auto=True, margin=20)
    pdf.set_title(kit.latin1_safe(title))
    pdf.set_author("Aurionpro CloudOps")
    pdf.set_creator("Aurionpro CloudOps")
    pdf.add_page()
    return pdf


def _by_account(rows):
    out = {}
    for r in rows:
        out.setdefault((r.get("account_name") or "Unknown account"), []).append(r)
    return sorted(out.items())


def findings_pdf(rows, *, scope_label: str, filter_label: str) -> bytes:
    pdf = _landscape(band_subtitle="Security Findings Report", band_right=scope_label, title="Security Findings Report")
    kit.title_block(pdf, "Security Findings", subtitle=f"{scope_label}  |  {filter_label}  |  generated {stamp(datetime.now(timezone.utc))}")
    count = lambda sev, items: sum(1 for r in items if r.get("severity") == sev)
    kit.kpi_strip(pdf, [
        {"label": "FINDINGS", "value": len(rows), "note": filter_label, "tone": "ink"},
        {"label": "HIGH", "value": count("HIGH", rows), "note": "act first", "tone": "crit"},
        {"label": "MEDIUM", "value": count("MEDIUM", rows), "note": "", "tone": "warn"},
        {"label": "LOW", "value": count("LOW", rows), "note": "", "tone": "ink"},
    ])
    if not rows:
        kit.banner(pdf, "No findings match this selection.")
        return bytes(pdf.output())
    groups = _by_account(rows)
    if len(groups) > 1:
        kit.section_header(pdf, "Summary by account")
        _wrap_table(pdf, ["Account", "High", "Medium", "Low", "Total"], (110, 30, 30, 30, 30),
                    [[name, str(count("HIGH", i)), str(count("MEDIUM", i)), str(count("LOW", i)), str(len(i))] for name, i in groups])
    shown = 0
    for name, items in groups:
        if shown >= PDF_MAX_ROWS:
            break
        part = items[:PDF_MAX_ROWS - shown]
        shown += len(part)
        kit.section_header(pdf, f"{name}  ({len(items)})")
        _wrap_table(pdf, ["Severity", "Finding", "Resource ID", "Details", "Status", "First seen", "Last seen"],
                    (18, 36, 76, 73, 18, 23, 23),
                    [[(r.get("severity") or "", _SEV_COLORS.get(r.get("severity"), kit.INK)),
                      CHECK_LABELS.get(r.get("check_id"), r.get("check_id") or ""), r.get("resource_id") or "",
                      r.get("description") or "", r.get("status") or "",
                      stamp(r.get("first_seen_at"))[:10], stamp(r.get("last_seen_at"))[:10]] for r in part])
    if shown < len(rows):
        kit.banner(pdf, f"This PDF lists the first {shown} of {len(rows)} findings. Download the CSV for all of them.")
    return bytes(pdf.output())


def inventory_pdf(rows, *, scope_label: str, filter_label: str) -> bytes:
    pdf = _landscape(band_subtitle="Resource Inventory Report", band_right=scope_label, title="Resource Inventory Report")
    kit.title_block(pdf, "Resource Inventory", subtitle=f"{scope_label}  |  {filter_label}  |  generated {stamp(datetime.now(timezone.utc))}")
    groups = _by_account(rows)
    kit.kpi_strip(pdf, [
        {"label": "RESOURCES", "value": len(rows), "note": filter_label, "tone": "ink"},
        {"label": "ACCOUNTS", "value": len(groups), "note": "", "tone": "ink"},
        {"label": "OPEN ALERTS", "value": sum(r.get("open_alerts", 0) for r in rows), "note": "", "tone": "warn"},
        {"label": "OPEN FINDINGS", "value": sum(r.get("open_findings", 0) for r in rows), "note": "security", "tone": "crit"},
    ])
    if not rows:
        kit.banner(pdf, "No resources match this selection.")
        return bytes(pdf.output())
    by_type = {}
    for r in rows:
        by_type[r.get("resource_type")] = by_type.get(r.get("resource_type"), 0) + 1
    kit.section_header(pdf, "Summary by type")
    _wrap_table(pdf, ["Type", "Count"], (90, 30), [[t, str(c)] for t, c in sorted(by_type.items(), key=lambda x: (-x[1], str(x[0])))])
    shown = 0
    for name, items in groups:
        if shown >= PDF_MAX_ROWS:
            break
        part = items[:PDF_MAX_ROWS - shown]
        shown += len(part)
        kit.section_header(pdf, f"{name}  ({len(items)})")
        _wrap_table(pdf, ["Type", "Name", "Resource ID", "Region", "State", "Env", "Alerts", "Findings"],
                    (26, 44, 102, 24, 20, 17, 15, 19),
                    [[r.get("resource_type") or "", r.get("name") or "", r.get("resource_id") or "", r.get("region") or "",
                      r.get("instance_state") or "", r.get("environment") or "", str(r.get("open_alerts", 0)),
                      str(r.get("open_findings", 0))] for r in part])
    if shown < len(rows):
        kit.banner(pdf, f"This PDF lists the first {shown} of {len(rows)} resources. Download the CSV for all of them and for tags.")
    return bytes(pdf.output())
