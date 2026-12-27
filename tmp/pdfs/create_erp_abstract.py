from pathlib import Path
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.lib.colors import HexColor, white
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Paragraph

root = Path(__file__).resolve().parents[2]
out = root / 'output/pdf/KNL_Consumable_ERP_Project_Abstract.pdf'
for name, file in [('Segoe','segoeui.ttf'),('SegoeBold','segoeuib.ttf')]:
    pdfmetrics.registerFont(TTFont(name, 'C:/Windows/Fonts/' + file))
W,H = A4
c = canvas.Canvas(str(out), pagesize=A4)
c.setTitle('KNL Consumable ERP | Project Abstract')
navy=HexColor('#142B43'); teal=HexColor('#007D78'); ink=HexColor('#21374A'); muted=HexColor('#506577'); pale=HexColor('#F0F6F6')
def rect(x,y,w,h,col,r=0):
    c.setFillColor(col)
    if r: c.roundRect(x,H-y-h,w,h,r,stroke=0,fill=1)
    else: c.rect(x,H-y-h,w,h,stroke=0,fill=1)
def text(x,y,s,size,font='Segoe',col=ink):
    c.setFillColor(col); c.setFont(font,size); c.drawString(x,H-y-size,s)
def paragraph(y,s,col=ink):
    p=Paragraph(s,ParagraphStyle('body',fontName='Segoe',fontSize=11.5,leading=17,textColor=col))
    _,h=p.wrap(W-96,700); p.drawOn(c,48,H-y-h); return h
rect(0,0,W,126,navy)
rect(48,25,30,4,teal,2)
text(48,37,'PROJECT ABSTRACT',9,'SegoeBold',HexColor('#A9DCD6'))
text(48,53,'KNL Consumable ERP',26,'SegoeBold',white)
text(48,91,'Production, consumable requirements and purchase planning',11,'Segoe',white)
text(48,146,'Project overview',15,'SegoeBold',navy)
paragraph(170,'The KNL Consumable ERP brings production orders, consumption norms, stock records and purchase planning into one system. Its purpose is to help the team understand which consumables are needed for each product and what may need to be purchased.')
text(48,239,'Problems we address',15,'SegoeBold',navy)
paragraph(263,'When production, material and stock information is spread across Excel files, matching part numbers and units can take time. Missing norms or stock balances can leave purchase quantities unavailable. Manual calculations and repeated entry also make it harder to trace how a quantity was obtained.')
text(48,348,'Our solution',15,'SegoeBold',navy)
paragraph(372,'The ERP supports monthly production uploads and a product master for consumables. Saved consumption norms are used to calculate requirements per product. The system flags missing or mismatched inputs for review and consolidates demand by consumable.')
paragraph(447,'Purchase planning uses the available requirement, previous closing stock, and the minimum stock and order quantity settings from Stock Management. The plan provides Normal and MD views and Excel export. Role based access, approvals and alerts support review of the workflow.')
rect(48,525,W-96,97,pale,8)
text(62,536,'Expected benefit',13,'SegoeBold',teal)
def inset(y,s):
    p=Paragraph(s,ParagraphStyle('inset',fontName='Segoe',fontSize=11,leading=16,textColor=ink))
    _,h=p.wrap(W-124,100); p.drawOn(c,62,H-y-h)
inset(560,'A shared view of demand and stock can reduce repeated work, make calculation steps easier to review and support more informed purchasing decisions.')
text(48,647,'Scope of review',15,'SegoeBold',navy)
paragraph(671,'The system highlights missing engineering inputs for review. Final quantities depend on approved norms and reliable stock data. The project team covers production and requirements, inventory and purchasing, and workflow and access.')
rect(48,766,W-96,1,HexColor('#DCE5EA'))
text(48,777,'KNL Consumable ERP  /  Project overview',9,'Segoe',muted)
c.save()
print(out)
