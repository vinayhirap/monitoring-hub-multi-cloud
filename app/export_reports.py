"""
CSV and PDF downloads for the Security Findings and Resources pages.

Same visual language as every other CloudOps PDF (app/pdf_kit.py). The resource report carries cloud facts only: no
alerts, findings, environment classification or collector timestamps. Resource ids are never truncated: Azure ids run
past 200 characters and a report that cuts them off cannot be acted on, so the id columns wrap.
Pure builders (rows in, bytes out): no database, no cloud calls.
"""
from datetime import datetime, timezone

from fpdf.enums import WrapMode
from fpdf.fonts import FontFace

from app import pdf_kit as kit
from app.cloud_catalog import PROVIDERS, tag_text  # noqa: F401  (tag_text is part of this module's interface)
from app.environment_governance import csv_text
from app.report_names import slug

PDF_MAX_ROWS = 3000

# check_id: (title, service, recommended action)
CHECKS = {
    "s3_bucket_public": ("Public S3 bucket", "Amazon S3",
                         "Turn on S3 Block Public Access; serve public content through CloudFront instead."),
    "sg_open_to_world": ("Security group open to the internet", "Amazon VPC",
                         "Limit the source to known IP ranges; use Session Manager or a VPN instead of open SSH / RDP."),
    "ebs_unencrypted": ("Unencrypted EBS volume", "Amazon EBS",
                        "Enable EBS encryption by default, then replace the volume from an encrypted snapshot copy."),
    "ebs_unattached": ("Unattached EBS volume", "Amazon EBS", "Snapshot if the data is needed, then delete the volume."),
    "iam_user_no_mfa": ("IAM user without MFA", "AWS IAM", "Require MFA for every console user."),
    "iam_stale_access_key": ("Old IAM access key", "AWS IAM", "Rotate the key, or delete it if it is no longer used."),
    "azure_nsg_open_to_world": ("Network security group open to the internet", "Azure Networking",
                                "Limit inbound rules to known IP ranges; use Azure Bastion for SSH / RDP."),
    "azure_storage_public_access": ("Storage account allows public blob access", "Azure Storage",
                                    "Disable anonymous blob access on the storage account."),
    "azure_storage_insecure_transport": ("Storage account allows HTTP access", "Azure Storage",
                                         "Require secure transfer (HTTPS only)."),
    "gcp_firewall_open_to_world": ("Firewall rule open to the internet", "Google VPC",
                                   "Limit source ranges; use Identity-Aware Proxy for SSH / RDP."),
    "gcp_gcs_bucket_public": ("Public Cloud Storage bucket", "Cloud Storage", "Remove allUsers and allAuthenticatedUsers."),
}
CHECK_LABELS = {k: v[0] for k, v in CHECKS.items()}
_SEVERITIES = ("HIGH", "MEDIUM", "LOW")
_SEV_COLORS = {"HIGH": (214, 62, 62), "MEDIUM": (196, 130, 30), "LOW": (110, 124, 150)}


def check_info(check_id):
    return CHECKS.get(check_id) or (str(check_id or "").replace("_", " ").capitalize(), "", "Review and remediate.")


def stamp(value) -> str:
    """DB timestamps are naive UTC."""
    return value.strftime("%Y-%m-%d %H:%M UTC") if isinstance(value, datetime) else str(value or "")


def day(value) -> str:
    return value.strftime("%Y-%m-%d") if isinstance(value, datetime) else str(value or "")[:10]


def export_filename(kind: str, scope: str, ext: str, product: str = "CloudOps") -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return "-".join(p for p in (product, kind, "Report", slug(scope, 36), today) if p) + f".{ext}"


def _short_name(resource_id: str) -> str:
    return str(resource_id or "").rstrip("/").split("/")[-1]


def _days_open(row):
    first = row.get("first_seen_at")
    if not isinstance(first, datetime):
        return ""
    end = row.get("resolved_at") if isinstance(row.get("resolved_at"), datetime) else datetime.now(timezone.utc).replace(tzinfo=None)
    return max((end - first).days, 0)


# ── Security findings ────────────────────────────────────────

FINDING_HEADER = ["Account", "Account ID", "Cloud", "Severity", "Finding", "Service", "Resource name", "Resource ID",
                  "Region", "Status", "Details", "Recommended action", "First detected", "Last detected", "Days open",
                  "Resolved on"]


def findings_csv(rows) -> str:
    out = []
    for r in rows:
        title, service, action = check_info(r.get("check_id"))
        out.append([r.get("account_name"), r.get("account_ref") or "",
                    PROVIDERS.get(r.get("account_provider") or "aws", r.get("account_provider")),
                    str(r.get("severity") or "").title(), title, service,
                    r.get("resource_name") or _short_name(r.get("resource_id")), r.get("resource_id"),
                    r.get("region") or "Global", str(r.get("status") or "").title(), r.get("description"), action,
                    day(r.get("first_seen_at")), day(r.get("last_seen_at")), _days_open(r), day(r.get("resolved_at"))])
    return csv_text(FINDING_HEADER, out)


# ── Resources ────────────────────────────────────────────────

INVENTORY_HEADER = ["Account", "Account ID", "Cloud", "Service", "Resource type", "Name", "Resource ID", "ARN", "Region",
                    "Region code", "Status", "Configuration", "Created", "Tagged", "Owner", "Tags"]


def inventory_csv(rows) -> str:
    return csv_text(INVENTORY_HEADER, [[
        r.get("account_name"), r.get("account_ref"), r.get("cloud"), r.get("service"), r.get("kind"), r.get("name"),
        r.get("resource_id"), r.get("arn"), r.get("region_name"), r.get("region"), r.get("status"), r.get("config"),
        r.get("created"), r.get("tagged"), r.get("owner"), r.get("tags"),
    ] for r in rows])


# ── PDF helpers ──────────────────────────────────────────────

def _wrap_table(pdf, headers, widths, rows):
    """A table whose cells wrap and whose header repeats on every page. Words wrap at spaces; long ids break anywhere."""
    pdf.set_font("Helvetica", "", 8)
    pdf.set_text_color(*kit.INK)
    pdf.set_draw_color(*kit.BORDER)
    head = FontFace(emphasis="BOLD", size_pt=7.5, color=kit.WHITE, fill_color=kit.NAVY)
    with pdf.table(col_widths=widths, width=sum(widths), line_height=4.2, padding=(1.2, 1.4), align="LEFT",
                   text_align="LEFT", v_align="TOP", headings_style=head, borders_layout="HORIZONTAL_LINES",
                   wrapmode=WrapMode.WORD) as table:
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


def _group_label(pdf, text, note=None):
    kit.ensure_room(pdf, 28)
    pdf.set_x(kit.MARGIN)
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_text_color(*kit.NAVY)
    pdf.multi_cell(0, 5, kit.latin1_safe(text), new_x="LMARGIN", new_y="NEXT", align="L")
    if note:
        pdf.set_font("Helvetica", "", 8)
        pdf.set_text_color(*kit.MUTED)
        pdf.multi_cell(0, 4.2, kit.latin1_safe(note), new_x="LMARGIN", new_y="NEXT", align="L")
    pdf.ln(1.2)


def _landscape(*, band_subtitle, band_right, title, product="CloudOps"):
    pdf = kit.BrandedPDF(orientation="L", format="A4")
    pdf.product = product
    pdf.band_subtitle, pdf.band_right, pdf.footer_ref = band_subtitle, band_right, ""
    pdf.alias_nb_pages()
    pdf.set_margins(kit.MARGIN, kit.MARGIN, kit.MARGIN)
    pdf.set_auto_page_break(auto=True, margin=20)
    pdf.set_title(kit.latin1_safe(title))
    author = f"Aurionpro {product}".rstrip()
    pdf.set_author(author)
    pdf.set_creator(author)
    pdf.add_page()
    return pdf


def _group(rows, key):
    out = {}
    for r in rows:
        out.setdefault(key(r), []).append(r)
    return out


def _count(items, severity):
    return sum(1 for r in items if r.get("severity") == severity)


def _resource_cell(name, resource_id):
    name, rid = str(name or ""), str(resource_id or "")
    return rid if not name or name == rid else f"{name}\n{rid}"


def findings_pdf(rows, *, scope_label: str, filter_label: str) -> bytes:
    pdf = _landscape(band_subtitle="Security Findings Report", band_right=scope_label, title="Security Findings Report")
    kit.title_block(pdf, "Security Findings", subtitle=f"{scope_label}  |  {filter_label}  |  generated {stamp(datetime.now(timezone.utc))}")
    kit.kpi_strip(pdf, [
        {"label": "FINDINGS", "value": len(rows), "note": filter_label, "tone": "ink"},
        {"label": "HIGH", "value": _count(rows, "HIGH"), "note": "fix first", "tone": "crit"},
        {"label": "MEDIUM", "value": _count(rows, "MEDIUM"), "note": "plan a fix", "tone": "warn"},
        {"label": "LOW", "value": _count(rows, "LOW"), "note": "housekeeping", "tone": "ink"},
    ])
    if not rows:
        kit.banner(pdf, "No findings match this selection.")
        return bytes(pdf.output())

    order = lambda item: (_SEVERITIES.index(item[0][0]) if item[0][0] in _SEVERITIES else 9, -len(item[1]))
    by_check = sorted(_group(rows, lambda r: (r.get("severity"), r.get("check_id"))).items(), key=order)
    kit.section_header(pdf, "What needs attention")
    _wrap_table(pdf, ["Severity", "Finding", "Count", "Recommended action"], (20, 72, 16, 159),
                [[(str(sev).title(), _SEV_COLORS.get(sev, kit.INK)), check_info(check)[0], str(len(items)), check_info(check)[2]]
                 for (sev, check), items in by_check])
    accounts = sorted(_group(rows, lambda r: r.get("account_name") or "").items())
    if len(accounts) > 1:
        kit.section_header(pdf, "Summary by account")
        _wrap_table(pdf, ["Account", "High", "Medium", "Low", "Total"], (147, 30, 30, 30, 30),
                    [[name, *(str(_count(items, s)) for s in _SEVERITIES), str(len(items))] for name, items in accounts])

    with_status = any(r.get("status") != "open" for r in rows)
    shown = 0
    for name, account_rows in accounts:
        if shown >= PDF_MAX_ROWS:
            break
        kit.ensure_room(pdf, 60)
        kit.section_header(pdf, f"{name}  ({len(account_rows)})")
        groups = sorted(_group(account_rows, lambda r: (r.get("severity"), r.get("check_id"))).items(), key=order)
        for (severity, check), items in groups:
            part = items[:max(PDF_MAX_ROWS - shown, 0)]
            if not part:
                break
            shown += len(part)
            title, _service, action = check_info(check)
            _group_label(pdf, f"{str(severity).title()}  |  {title}  ({len(items)})", action)
            headers = ["Resource", "Region", "Details", "First detected", "Days open"]
            widths = [92, 30, 105, 23, 17]
            if with_status:
                headers.append("Status")
                widths[2] -= 18
                widths.append(18)
            _wrap_table(pdf, headers, widths, [
                [_resource_cell(r.get("resource_name"), r.get("resource_id")), r.get("region") or "Global",
                 r.get("description") or "", day(r.get("first_seen_at")), str(_days_open(r))]
                + ([str(r.get("status") or "").title()] if with_status else []) for r in part])
    if shown < len(rows):
        kit.banner(pdf, f"This PDF lists the first {shown} of {len(rows)} findings. Download the CSV for all of them.")
    return bytes(pdf.output())


def inventory_pdf(rows, *, scope_label: str, filter_label: str) -> bytes:
    pdf = _landscape(band_subtitle="Cloud Resource Report", band_right=scope_label, title="Cloud Resource Report", product="")
    kit.title_block(pdf, "Cloud Resource Report", subtitle=f"{scope_label}  |  {filter_label}  |  generated {stamp(datetime.now(timezone.utc))}")
    services = _group(rows, lambda r: r.get("service") or "")
    regions = _group(rows, lambda r: r.get("region_name") or "")
    accounts = sorted(_group(rows, lambda r: (r.get("account_name") or "", r.get("cloud") or "", r.get("account_ref") or "")).items())
    kit.kpi_strip(pdf, [
        {"label": "RESOURCES", "value": len(rows), "note": filter_label, "tone": "ink"},
        {"label": "SERVICES", "value": len(services), "note": "", "tone": "ink"},
        {"label": "REGIONS", "value": len(regions), "note": "", "tone": "ink"},
        {"label": "TAGGED", "value": sum(1 for r in rows if r.get("tagged") == "Yes"),
         "note": f"of {len(rows)} resources", "tone": "ink"},
    ])
    if not rows:
        kit.banner(pdf, "No resources match this selection.")
        return bytes(pdf.output())

    kit.section_header(pdf, "Resources by service")
    kinds = _group(rows, lambda r: (r.get("service") or "", r.get("kind") or ""))
    _wrap_table(pdf, ["Service", "Resource type", "Count"], (110, 100, 30),
                [[s, k, str(len(i))] for (s, k), i in sorted(kinds.items(), key=lambda x: (-len(services[x[0][0]]), x[0]))])
    kit.section_header(pdf, "Resources by region")
    _wrap_table(pdf, ["Region", "Count"], (110, 30), [[n, str(len(i))] for n, i in sorted(regions.items(), key=lambda x: -len(x[1]))])

    shown = 0
    for (name, cloud, ref), account_rows in accounts:
        if shown >= PDF_MAX_ROWS:
            break
        kit.ensure_room(pdf, 60)
        kit.section_header(pdf, f"{name}  ({cloud}{' ' + ref if ref else ''})  -  {len(account_rows)} resources")
        for service, items in sorted(_group(account_rows, lambda r: r.get("service") or "").items()):
            part = items[:max(PDF_MAX_ROWS - shown, 0)]
            if not part:
                break
            shown += len(part)
            _group_label(pdf, f"{service}  ({len(items)})")
            _wrap_table(pdf, ["Resource", "Type", "Region", "Status", "Configuration", "Created", "Tags"],
                        (90, 30, 32, 20, 63, 19, 13),
                        [[_resource_cell(r.get("name"), r.get("resource_id")), r.get("kind"), r.get("region_name"),
                          r.get("status"), r.get("config") or "-", r.get("created") or "-", r.get("tagged") or "-"]
                         for r in part])
    if shown < len(rows):
        kit.banner(pdf, f"This PDF lists the first {shown} of {len(rows)} resources. Download the CSV for all of them.")
    else:
        kit.footnote(pdf, "Full ARNs and tag values are in the CSV download.")
    return bytes(pdf.output())
