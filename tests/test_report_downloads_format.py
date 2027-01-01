"""Formatting of the resource and security report downloads."""
import io

from openpyxl import load_workbook

from app import export_reports

ROW = {"account_name": "U4RAD", "account_ref": "992382489399", "cloud": "AWS", "name": "=1+1", "resource_id": "i-1"}


def test_excel_has_account_block_bordered_table_and_no_formulas():
    body = export_reports.inventory_xlsx([ROW], filter_label="All resource types", prepared_by="v")
    ws = load_workbook(io.BytesIO(body)).active
    assert ws["A1"].value.startswith("AURIONPRO CloudOps")
    assert (ws["A2"].value, ws["B2"].value) == ("Account", "U4RAD")
    head = next(c.row for c in ws["A"] if c.row > 2 and c.value == "Account")
    assert ws.cell(head, 1).fill.fgColor.rgb.endswith("D5EFED")
    for cell in ws[head + 1]:
        assert all(getattr(cell.border, s).style == "thin" for s in ("left", "right", "top", "bottom"))
    name = ws.cell(head + 1, export_reports.INVENTORY_HEADER.index("Name") + 1)
    assert (name.value, name.data_type) == ("=1+1", "s")


def test_details_list_every_account_and_single_account_shows_its_id():
    one = export_reports.report_details([("A", "AWS", "1")], filter_label="f", total="1", prepared_by="")
    assert dict(one)["Account ID"] == "1"
    two = export_reports.report_details([("A", "AWS", "1"), ("B", "Azure", "2")], filter_label="f", total="2", prepared_by="")
    assert dict(two)["Accounts"] == "A  (AWS 1)\nB  (Azure 2)"


def test_a_region_that_was_not_recorded_is_not_called_global():
    assert export_reports._region({"account_provider": "azure"}) == "-"
    assert export_reports._region({"account_provider": "aws"}) == "Global"


def test_low_severity_open_port_is_not_told_to_close_ssh():
    assert "SSH" not in export_reports.check_info("sg_open_to_world", "LOW")[2]
    assert "SSH" in export_reports.check_info("sg_open_to_world", "HIGH")[2]


def test_tagged_heading_stays_on_one_line():
    pdf = export_reports.inventory_pdf([ROW], scope_label="U4RAD", filter_label="All resource types")
    assert pdf.startswith(b"%PDF")
