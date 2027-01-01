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

from app import export_xlsx
from app import pdf_kit as kit
from app.cloud_catalog import PROVIDERS, region_name, tag_text  # noqa: F401  (tag_text is part of this module's interface)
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
_GRID = (166, 176, 192)        # table borders
_HEAD_FILL = (213, 239, 237)   # light teal behind the heading row, dark text on top
_LABEL_FILL = (238, 242, 247)
_SEV_COLORS = {"HIGH": (214, 62, 62), "MEDIUM": (196, 130, 30), "LOW": (110, 124, 150)}


# A port such as 80 or 443 open to everyone is often intended, so LOW is not told to close SSH / RDP.
_LOW_PORT_CHECKS = {"sg_open_to_world", "azure_nsg_open_to_world", "gcp_firewall_open_to_world"}
_LOW_PORT_ACTION = "Confirm these ports are meant to be public (for example web ports on a load balancer); otherwise limit the source."


def check_info(check_id, severity=None):
    if check_id in _LOW_PORT_CHECKS and str(severity or "").upper() == "LOW":
        title, service, _ = CHECKS[check_id]
        return title, service, _LOW_PORT_ACTION
    return CHECKS.get(check_id) or (str(check_id or "").replace("_", " ").capitalize(), "", "Review and remediate.")


def stamp(value) -> str:
    """DB timestamps are naive UTC."""
    return value.strftime("%Y-%m-%d %H:%M UTC") if isinstance(value, datetime) else str(value or "")


def day(value) -> str:
    return value.strftime("%Y-%m-%d") if isinstance(value, datetime) else str(value or "")[:10]


def export_filename(kind: str, scope: str, ext: str) -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return "-".join(p for p in ("CloudOps", kind, "Report", slug(scope, 36), today) if p) + f".{ext}"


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


def _region(row) -> str:
    """Region by name. Only AWS leaves it empty for global services; elsewhere empty means it was not recorded."""
    if row.get("region"):
        return region_name(row["region"])
    return "Global" if (row.get("account_provider") or "aws") == "aws" else "-"


def _cloud(row) -> str:
    return PROVIDERS.get(row.get("account_provider") or "aws", row.get("account_provider"))


def _finding_rows(rows) -> list:
    out = []
    for r in rows:
        title, service, action = check_info(r.get("check_id"), r.get("severity"))
        out.append([r.get("account_name"), r.get("account_ref") or "", _cloud(r),
                    str(r.get("severity") or "").title(), title, service,
                    r.get("resource_name") or _short_name(r.get("resource_id")), r.get("resource_id"),
                    _region(r), str(r.get("status") or "").title(), r.get("description"), action,
                    day(r.get("first_seen_at")), day(r.get("last_seen_at")), _days_open(r), day(r.get("resolved_at"))])
    return out


def findings_csv(rows) -> str:
    return csv_text(FINDING_HEADER, _finding_rows(rows))


def report_details(accounts, *, filter_label: str, total: str, prepared_by: str) -> list:
    """The block under the title. accounts: (name, cloud, account id) per account in the report."""
    unique = sorted({(str(n or ""), str(c or ""), str(i or "")) for n, c, i in accounts})
    single = len(unique) == 1
    lines = [n if single else f"{n}  ({c} {i})".rstrip() for n, c, i in unique]
    out = [("Account" if single else "Accounts", "\n".join(lines) or "No matching records")]
    if single:
        out += [("Account ID", unique[0][2] or "-"), ("Cloud", unique[0][1])]
    out += [("Filter", filter_label), ("Total", total),
            ("Generated on", stamp(datetime.now(timezone.utc)))]
    if prepared_by:
        out.append(("Generated by", prepared_by))
    return out


def _finding_details(rows, filter_label, prepared_by):
    return report_details([(r.get("account_name"), _cloud(r), r.get("account_ref")) for r in rows],
                          filter_label=filter_label, total=f"{len(rows)} findings", prepared_by=prepared_by)


def findings_xlsx(rows, *, filter_label: str, prepared_by: str = "") -> bytes:
    return export_xlsx.workbook(
        sheet="Security findings", title="Security Findings Report",
        details=_finding_details(rows, filter_label, prepared_by), header=FINDING_HEADER,
        widths=(22, 18, 9, 11, 34, 18, 30, 52, 24, 10, 52, 52, 14, 14, 11, 13), rows=_finding_rows(rows),
        centred=("Severity", "Status", "First detected", "Last detected", "Days open", "Resolved on"))


# ── Resources ────────────────────────────────────────────────

INVENTORY_HEADER = ["Account", "Account ID", "Cloud", "Service", "Resource type", "Name", "Resource ID", "ARN", "Region",
                    "Region code", "Status", "Configuration", "Created", "Tagged", "Owner", "Tags"]


def _inventory_rows(rows) -> list:
    return [[r.get("account_name"), r.get("account_ref"), r.get("cloud"), r.get("service"), r.get("kind"), r.get("name"),
             r.get("resource_id"), r.get("arn"), r.get("region_name"), r.get("region"), r.get("status"), r.get("config"),
             r.get("created"), r.get("tagged"), r.get("owner"), r.get("tags")] for r in rows]


def inventory_csv(rows) -> str:
    return csv_text(INVENTORY_HEADER, _inventory_rows(rows))


def _inventory_details(rows, filter_label, prepared_by):
    return report_details([(r.get("account_name"), r.get("cloud"), r.get("account_ref")) for r in rows],
                          filter_label=filter_label, total=f"{len(rows)} resources", prepared_by=prepared_by)


def inventory_xlsx(rows, *, filter_label: str, prepared_by: str = "") -> bytes:
    return export_xlsx.workbook(
        sheet="Cloud resources", title="Cloud Resource Report",
        details=_inventory_details(rows, filter_label, prepared_by), header=INVENTORY_HEADER,
        widths=(22, 18, 9, 26, 18, 32, 42, 52, 24, 15, 13, 44, 13, 9, 16, 52), rows=_inventory_rows(rows),
        centred=("Status", "Created", "Tagged"))


# ── PDF helpers ──────────────────────────────────────────────

def _wrap_table(pdf, headers, widths, rows, centred=()):
    """A table whose cells wrap and whose header repeats on every page. Words wrap at spaces; long ids break anywhere."""
    pdf.set_font("Helvetica", "", 8)
    pdf.set_text_color(*kit.INK)
    pdf.set_draw_color(*_GRID)
    head = FontFace(emphasis="BOLD", size_pt=8, color=kit.NAVY, fill_color=_HEAD_FILL)
    with pdf.table(col_widths=widths, width=sum(widths), line_height=4.2, padding=(1.2, 1.4), align="LEFT",
                   text_align=tuple("CENTER" if h in centred else "LEFT" for h in headers), v_align="TOP",
                   headings_style=head, borders_layout="ALL",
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


def _details_block(pdf, details):
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(*kit.INK)
    pdf.set_draw_color(*_GRID)
    width = pdf.w - 2 * kit.MARGIN
    label = FontFace(emphasis="BOLD", color=kit.NAVY, fill_color=_LABEL_FILL)
    with pdf.table(col_widths=(40, width - 40), width=width, line_height=4.8, padding=(1.1, 2), align="LEFT",
                   text_align="LEFT", first_row_as_headings=False, borders_layout="ALL") as table:
        for name, value in details:
            row = table.row()
            row.cell(name, style=label)
            row.cell(kit.latin1_safe(value))
    pdf.set_draw_color(*kit.BORDER)
    pdf.ln(5)


def _group_label(pdf, text, note=None):
    kit.ensure_room(pdf, 44)   # heading, table header and a four-line first row stay together
    pdf.set_x(kit.MARGIN)
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_text_color(*kit.NAVY)
    pdf.multi_cell(0, 5, kit.latin1_safe(text), new_x="LMARGIN", new_y="NEXT", align="L")
    if note:
        pdf.set_font("Helvetica", "", 8)
        pdf.set_text_color(*kit.MUTED)
        pdf.multi_cell(0, 4.2, kit.latin1_safe(note), new_x="LMARGIN", new_y="NEXT", align="L")
    pdf.ln(1.2)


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


def findings_pdf(rows, *, scope_label: str, filter_label: str, prepared_by: str = "") -> bytes:
    pdf = _landscape(band_subtitle="Security Findings Report", band_right=scope_label, title="Security Findings Report")
    kit.title_block(pdf, "Security Findings Report")
    _details_block(pdf, _finding_details(rows, filter_label, prepared_by))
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
                [[(str(sev).title(), _SEV_COLORS.get(sev, kit.INK)), check_info(check)[0], str(len(items)), check_info(check, sev)[2]]
                 for (sev, check), items in by_check], centred=("Count",))
    accounts = sorted(_group(rows, lambda r: r.get("account_name") or "").items())
    if len(accounts) > 1:
        kit.section_header(pdf, "Summary by account")
        _wrap_table(pdf, ["Account", "Cloud", "Account ID", "High", "Medium", "Low", "Total"], (73, 20, 82, 23, 23, 23, 23),
                    [[name, _cloud(items[0]), items[0].get("account_ref") or "-",
                      *(str(_count(items, s)) for s in _SEVERITIES), str(len(items))] for name, items in accounts],
                    centred=("High", "Medium", "Low", "Total"))

    with_status = any(r.get("status") != "open" for r in rows)
    shown = 0
    for name, account_rows in accounts:
        if shown >= PDF_MAX_ROWS:
            break
        kit.ensure_room(pdf, 60)
        ref = account_rows[0].get("account_ref")
        kit.section_header(pdf, f"{name}  ({_cloud(account_rows[0])}{' ' + ref if ref else ''})  -  {len(account_rows)} findings")
        groups = sorted(_group(account_rows, lambda r: (r.get("severity"), r.get("check_id"))).items(), key=order)
        for (severity, check), items in groups:
            part = items[:max(PDF_MAX_ROWS - shown, 0)]
            if not part:
                break
            shown += len(part)
            title, _service, action = check_info(check, severity)
            _group_label(pdf, f"{str(severity).title()}  |  {title}  ({len(items)})", action)
            headers = ["Resource", "Region", "Details", "First detected", "Days open"]
            widths = [84, 34, 100, 29, 20]
            if with_status:
                headers.append("Status")
                widths[2] -= 18
                widths.append(18)
            _wrap_table(pdf, headers, widths, [
                [_resource_cell(r.get("resource_name"), r.get("resource_id")), _region(r),
                 r.get("description") or "", day(r.get("first_seen_at")), str(_days_open(r))]
                + ([str(r.get("status") or "").title()] if with_status else []) for r in part],
                        centred=("First detected", "Days open", "Status"))
    if shown < len(rows):
        kit.banner(pdf, f"This PDF lists the first {shown} of {len(rows)} findings. Download the CSV for all of them.")
    return bytes(pdf.output())


def inventory_pdf(rows, *, scope_label: str, filter_label: str, prepared_by: str = "") -> bytes:
    pdf = _landscape(band_subtitle="Cloud Resource Report", band_right=scope_label, title="Cloud Resource Report")
    kit.title_block(pdf, "Cloud Resource Report")
    _details_block(pdf, _inventory_details(rows, filter_label, prepared_by))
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
    _wrap_table(pdf, ["Service", "Resource type", "Count"], (130, 107, 30),
                [[s, k, str(len(i))] for (s, k), i in sorted(kinds.items(), key=lambda x: (-len(services[x[0][0]]), x[0]))],
                centred=("Count",))
    kit.section_header(pdf, "Resources by region")
    _wrap_table(pdf, ["Region", "Count"], (237, 30), [[n, str(len(i))] for n, i in sorted(regions.items(), key=lambda x: -len(x[1]))],
                centred=("Count",))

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
            _wrap_table(pdf, ["Resource", "Type", "Region", "Status", "Configuration", "Created", "Tagged"],
                        (84, 30, 34, 22, 59, 20, 18),
                        [[_resource_cell(r.get("name"), r.get("resource_id")), r.get("kind"), r.get("region_name"),
                          r.get("status"), r.get("config") or "-", r.get("created") or "-", r.get("tagged") or "-"]
                         for r in part], centred=("Status", "Created", "Tagged"))
    if shown < len(rows):
        kit.banner(pdf, f"This PDF lists the first {shown} of {len(rows)} resources. Download the CSV for all of them.")
    else:
        kit.footnote(pdf, "Full ARNs and tag values are in the CSV download.")
    return bytes(pdf.output())
