"""Read-only serialization shared by CSV and XLSX; no external worksheet engine."""
import csv
from io import BytesIO, StringIO
import re
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

CSV_MIME = "text/csv; charset=utf-8"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
HEADER = ("Раздел","Показатель","Значение","Единица","Методика")
ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def export_rows(report):
    f = report["filters"]
    selected_branch=next((x["name"] for x in report["branches"] if x["id"] == f["branch"]),"Все филиалы")
    selected_user=next((x["name"] for x in report["employees"] if x["id"] == f["employee"]),"Все сотрудники")
    yield HEADER
    for name,value in (("Период с",f["from"]),("Период по",f["to"]),("Часовой пояс",report["timezone"]),("Филиал",selected_branch),("Сотрудник",selected_user)):
        yield ("Фильтры",name,value,"","")
    for section in report["sections"]:
        for item in section["rows"]:
            yield (section["label"],item["label"],item["empty"] if item["value"] is None else item["value"],item["unit"] if item["value"] is not None else "",item["detail"])


def safe_csv_cell(value):
    if isinstance(value,str) and (value.lstrip().startswith(("=","+","-","@")) or value.startswith(("\t","\r","\n"))):
        return "'" + value
    return value


def csv_bytes(report):
    io=StringIO(newline="")
    writer=csv.writer(io,lineterminator="\r\n")
    for row in export_rows(report):
        writer.writerow([safe_csv_cell(v) for v in row])
    return io.getvalue().encode("utf-8-sig")


def write_xlsx(report):
    base="http://schemas.openxmlformats.org"
    types=base+"/package/2006/content-types"
    relationships=base+"/package/2006/relationships"
    docrel=base+"/officeDocument/2006/relationships"
    ss=base+"/spreadsheetml/2006/main"
    content=f'''<Types xmlns="{types}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>'''
    root_rels=f'<Relationships xmlns="{relationships}"><Relationship Id="rId1" Type="{docrel}/officeDocument" Target="xl/workbook.xml"/></Relationships>'
    wb=f'<workbook xmlns="{ss}" xmlns:r="{docrel}"><sheets><sheet name="Аналитика" sheetId="1" r:id="rId1"/></sheets></workbook>'
    wb_rels=f'<Relationships xmlns="{relationships}"><Relationship Id="rId1" Type="{docrel}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'
    out=BytesIO()
    prefix='<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    with ZipFile(out,"w",compression=ZIP_DEFLATED) as z:
        for path,data in (("[Content_Types].xml",content),("_rels/.rels",root_rels),("xl/workbook.xml",wb),("xl/_rels/workbook.xml.rels",wb_rels)):
            z.writestr(path,(prefix+data).encode())
        with z.open("xl/worksheets/sheet1.xml","w") as sheet:
            sheet.write((prefix+f'<worksheet xmlns="{ss}"><sheetData>').encode())
            for n,row in enumerate(export_rows(report),1):
                cells=[]
                for letter,value in zip("ABCDE",row):
                    tag=f"{letter}{n}"
                    if isinstance(value,(int,float)):
                        cells.append(f'<c r="{tag}" t="n"><v>{value}</v></c>')
                    else:
                        text=escape(ILLEGAL.sub("",str(value)))
                        cells.append(f'<c r="{tag}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>')
                sheet.write((f'<row r="{n}">'+''.join(cells)+'</row>').encode())
            sheet.write(b'</sheetData></worksheet>')
    return out.getvalue()
