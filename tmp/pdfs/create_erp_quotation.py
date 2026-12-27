from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Paragraph
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'output/pdf/KNL_Consumable_ERP_Quotation_52000.pdf'
for name, file in [('Segoe', 'segoeui.ttf'), ('SegoeBold', 'segoeuib.ttf')]:
    pdfmetrics.registerFont(TTFont(name, 'C:/Windows/Fonts/' + file))
pdfmetrics.registerFontFamily('Segoe', normal='Segoe', bold='SegoeBold')
W, H = A4
navy = colors.HexColor('#142B43')
teal = colors.HexColor('#007D78')
ink = colors.HexColor('#21374A')
muted = colors.HexColor('#506577')
line = colors.HexColor('#DCE5EA')
wash = colors.HexColor('#F0F6F6')
white = colors.white
c = canvas.Canvas(str(OUT), pagesize=A4)
c.setTitle('KNL Consumable ERP | Project Quotation')
c.setAuthor('KNL Consumable ERP Project Team')

def box(x, top, w, h, color, radius=0):
    c.setFillColor(color)
    if radius:
        c.roundRect(x, H-top-h, w, h, radius, stroke=0, fill=1)
    else:
        c.rect(x, H-top-h, w, h, stroke=0, fill=1)

def label(x, top, s, size=10, font='Segoe', color=ink, right=False):
    c.setFillColor(color)
    c.setFont(font, size)
    (c.drawRightString if right else c.drawString)(x, H-top-size, s)

def para(x, top, width, s, size=10.5, leading=15, color=ink, font='Segoe'):
    style = ParagraphStyle('p', fontName=font, fontSize=size, leading=leading,
                           textColor=color, spaceAfter=0)
    p = Paragraph(s, style)
    _, h = p.wrap(width, 800)
    p.drawOn(c, x, H-top-h)
    return h

def rule(top):
    box(44, top, W-88, 0.7, line)

def footer(n):
    rule(791)
    label(44, 803, 'KNL  /  CONSUMABLE ERP     •     PROJECT QUOTATION', 8, color=muted)
    label(W-44, 803, f'{n} / 2', 8, color=muted, right=True)

today = date.today()
ref = 'KNL-ERP-Q-' + today.strftime('%Y%m%d')
box(0, 0, W, 182, navy)
box(44, 32, 29, 4, teal, 2)
label(44, 45, 'PROJECT QUOTATION', 10, 'SegoeBold', colors.HexColor('#A9DCD6'))
label(44, 65, 'KNL Consumable ERP', 29, 'SegoeBold', white)
label(44, 108, 'Software development & workflow implementation', 13, color=white)
label(44, 150, ref, 9, color=colors.HexColor('#C9DAE4'))
label(W-44, 150, today.strftime('%d %b %Y'), 9, color=colors.HexColor('#C9DAE4'), right=True)

label(44, 202, 'PREPARED FOR', 9, 'SegoeBold', teal)
label(44, 216, 'Company Owner / Management, KNL', 15, 'SegoeBold')
para(44, 243, W-88, 'We submit this quotation for the ERP project work covering production inputs, consumable requirements, inventory and purchase planning, and workflow visibility.')

box(44, 295, W-88, 67, wash, 9)
label(58, 305, 'QUOTED PROJECT AMOUNT', 9, 'SegoeBold', teal)
label(58, 321, '₹52,000', 24, 'SegoeBold', navy)
label(W-58, 328, 'Fifty Two Thousand Indian Rupees Only', 9, color=muted, right=True)

label(44, 382, 'Scope & proposed price allocation', 17, 'SegoeBold', navy)
para(44, 409, W-88, 'The amounts below allocate the quoted total across work packages for review.', 10, 14, muted)
box(44, 434, W-88, 26, navy, 4)
label(55, 439, 'WORK PACKAGE', 9, 'SegoeBold', white)
label(W-55, 439, 'AMOUNT', 9, 'SegoeBold', white, True)

items = [
    ('Product & production data', 'Product and consumable masters, category views and monthly production upload.', '₹12,000'),
    ('Consumption & requirements', 'Norm configuration, per product calculations, review of missing inputs and exports.', '₹12,000'),
    ('Inventory & purchase planning', 'Stock statement and management, monthly purchase calculations and Normal / MD views.', '₹14,000'),
    ('Workflow & access', 'Role based access, approval flows, alerts and workflow visibility.', '₹8,000'),
    ('Integration & refinement', 'GRN input integration, spreadsheet editing and export improvements, and fixes across modules.', '₹6,000'),
]
top = 460
for i, (title, detail, amount) in enumerate(items):
    if i % 2 == 0:
        box(44, top, W-88, 52, colors.HexColor('#F5F8FA'))
    label(55, top+5, title, 11, 'SegoeBold')
    para(55, top+22, W-205, detail, 9, 12, muted)
    label(W-55, top+13, amount, 12, 'SegoeBold', navy, True)
    top += 52
rule(top)
label(55, top+7, 'TOTAL QUOTED', 11, 'SegoeBold', teal)
label(W-55, top+5, '₹52,000', 15, 'SegoeBold', navy, True)
footer(1)
c.showPage()

box(0, 0, W, 91, navy)
label(44, 22, 'KNL Consumable ERP', 19, 'SegoeBold', white)
label(44, 53, 'Team contributions & commercial details', 11, color=colors.HexColor('#C9DAE4'))
label(44, 112, 'Project team', 17, 'SegoeBold', navy)
para(44, 139, W-88, 'The team worked across the following areas of the ERP. Responsibilities are shown by domain.', 10, 14, muted)
teams = [
    ('Muneeskumar', 'Inventory & purchase planning', 'Consumable and supplier data, stock statements and management, purchase calculations, purchase plan views and exports, and PO / GRN integration.'),
    ('Yathishmuthaiya', 'Production & requirements', 'Production and product data, consumption norms, calculation of consumable demand per product, and visibility of missing or mismatched inputs.'),
    ('Keerthivasan', 'Workflow, access & alerts', 'Plant workflow coordination, role based access, approvals and alerts to support controlled review and operational visibility.'),
]
top = 169
for name, area, detail in teams:
    box(44, top, W-88, 83, wash, 8)
    label(57, top+8, name, 13, 'SegoeBold', navy)
    label(W-57, top+10, area, 10, 'SegoeBold', teal, True)
    para(57, top+30, W-114, detail, 10, 14)
    top += 94

label(44, 463, 'Scope notes', 16, 'SegoeBold', navy)
para(44, 489, W-88, 'The quotation covers the documented ERP development and integration work described above. Engineering approval of incomplete source data remains with KNL. Missing inputs can be retained for review and are excluded from calculations until complete and approved.', 10.5, 15)
rule(553)
label(44, 567, 'Commercial details', 16, 'SegoeBold', navy)
para(44, 593, W-88, '<b>Amount:</b> ₹52,000 as quoted. GST applicability and whether tax is included or additional are to be confirmed before invoicing.', 10.5, 15)
para(44, 630, W-88, '<b>Payment:</b> Payment schedule and any support period are to be agreed with the owner. New features and third party or hosting charges require separate agreement.', 10.5, 15)
rule(680)
label(44, 694, 'Prepared by', 9, 'SegoeBold', teal)
label(44, 710, 'KNL Consumable ERP Project Team', 12, 'SegoeBold', navy)
label(320, 694, 'Accepted by', 9, 'SegoeBold', teal)
box(320, 732, W-364, 0.8, line)
label(320, 736, 'Name / signature / date', 9, color=muted)
footer(2)
c.save()
print(OUT)
