#!/usr/bin/env python3
"""Generate the SmartBell Pi 5 wiring guide PDF (exact pins + components).

Covers: 40-pin T-Cobbler, MAX98357A amplifier + speaker, 2.8" ILI9341 SPI
display, panic button, status LED, RTC battery, the passive components, and an
engineering note on why a 3.5" RPi-LCD HAT does NOT fit this project.
"""
import os
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.enums import TA_CENTER
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, ListFlowable, ListItem

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONT_DIR = os.path.join(ROOT, "assets", "fonts")

FONT, FONT_B = "Helvetica", "Helvetica-Bold"
_reg = os.path.join(FONT_DIR, "DejaVuSans.ttf")
_regb = os.path.join(FONT_DIR, "DejaVuSans-Bold.ttf")
if os.path.exists(_reg):
    pdfmetrics.registerFont(TTFont("DejaVu", _reg))
    pdfmetrics.registerFont(TTFont("DejaVu-Bold", _regb if os.path.exists(_regb) else _reg))
    FONT, FONT_B = "DejaVu", "DejaVu-Bold"

styles = getSampleStyleSheet()
NAVY = colors.HexColor("#1a3c5e")
H1 = ParagraphStyle("H1", parent=styles["Title"], fontName=FONT_B, fontSize=19, spaceAfter=2, textColor=NAVY)
SUB = ParagraphStyle("SUB", parent=styles["Normal"], fontName=FONT, fontSize=9.5, alignment=TA_CENTER,
                     textColor=colors.HexColor("#555"), spaceAfter=12)
H2 = ParagraphStyle("H2", parent=styles["Heading2"], fontName=FONT_B, fontSize=12.5, textColor=NAVY,
                    spaceBefore=12, spaceAfter=5)
BODY = ParagraphStyle("BODY", parent=styles["Normal"], fontName=FONT, fontSize=9.3, leading=12.5, spaceAfter=4)
CELL = ParagraphStyle("CELL", parent=styles["Normal"], fontName=FONT, fontSize=8.7, leading=10.5)
CELLB = ParagraphStyle("CELLB", parent=styles["Normal"], fontName=FONT_B, fontSize=8.7, leading=10.5, textColor=colors.white)
NOTE = ParagraphStyle("NOTE", parent=styles["Normal"], fontName=FONT, fontSize=8.6, leading=11.5,
                      textColor=colors.HexColor("#444"), spaceBefore=2)

HEADER_BG = NAVY
GRID = colors.HexColor("#b8c4d0")
ALT = colors.HexColor("#eef3f8")
WARN_BG = colors.HexColor("#fdecea")


def P(t, b=False):
    return Paragraph(t, CELLB if b else CELL)


def table(headers, rows, widths, hi_rows=None):
    hi_rows = hi_rows or []
    data = [[P(h, True) for h in headers]] + [[P(c) for c in r] for r in rows]
    t = Table(data, colWidths=widths, repeatRows=1)
    st = [("BACKGROUND", (0, 0), (-1, 0), HEADER_BG),
          ("GRID", (0, 0), (-1, -1), 0.5, GRID),
          ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
          ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
          ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5)]
    for i in range(1, len(data)):
        if i % 2 == 0:
            st.append(("BACKGROUND", (0, i), (-1, i), ALT))
    for r in hi_rows:
        st.append(("BACKGROUND", (0, r), (-1, r), colors.HexColor("#fff4e5")))
    t.setStyle(TableStyle(st))
    return t


def bullets(items):
    return ListFlowable([ListItem(Paragraph(x, BODY), leftIndent=10) for x in items],
                        bulletType="bullet", start="•", leftIndent=12)


story = []
story.append(Paragraph("SmartBell — Raspberry Pi 5 Wiring Guide", H1))
story.append(Paragraph("Exact pin connections for the bell amplifier &amp; speaker, the 2.8\" SPI display, "
                       "the panic button, the status LED, the RTC and the passive components", SUB))

story.append(Paragraph("A. Connect through a 40-pin GPIO T-Cobbler", H2))
story.append(Paragraph("Recommended so every GPIO is labelled on the breadboard.", BODY))
story.append(table(["#", "Item", "Exact spec", "Qty"],
                   [["1", "GPIO breakout", "40-pin GPIO T-Cobbler + 40-pin ribbon cable", "1"]],
                   [10*mm, 32*mm, 105*mm, 14*mm]))
story.append(Paragraph("Push the ribbon onto the Pi 5 40-pin header and the T-Cobbler onto a breadboard; "
                       "all pins below are then available as labelled rows. Power off the Pi while wiring.", NOTE))

story.append(Paragraph("B. Amplifier (MAX98357A) + speaker → Pi 5  (EXACT PINS)", H2))
story.append(table(["Amp pin", "Pi signal", "BCM", "Pi physical pin"],
                   [["VIN", "5V", "—", "2"],
                    ["GND", "GND", "—", "6"],
                    ["BCLK", "I²S bit clock", "GPIO18", "12"],
                    ["LRC", "I²S word/LR clock", "GPIO19", "35"],
                    ["DIN", "I²S data", "GPIO21", "40"],
                    ["GAIN", "leave open (= 9 dB)", "—", "—"],
                    ["SD", "leave open (= enabled)", "—", "—"]],
                   [26*mm, 50*mm, 30*mm, 30*mm]))
story.append(Paragraph("<b>Speaker:</b> amp <b>“+”</b> → speaker +, amp <b>“−”</b> → speaker − "
                       "(4 Ω, 3 W). The speaker is NOT connected to Pi GND (bridge-tied output).", BODY))
story.append(Paragraph("<b>Decoupling (do this):</b> place a <b>1000 µF</b> + a <b>0.1 µF</b> capacitor "
                       "across the amp’s <b>VIN ↔ GND</b>, right next to the amp, to stop the 5 V rail "
                       "dipping on loud rings (mind electrolytic polarity: stripe = negative).", NOTE))

story.append(Paragraph("C. 2.8\" ILI9341 SPI display → Pi 5  (EXACT PINS)", H2))
story.append(table(["Display pin", "Pi signal", "BCM", "Pi physical pin"],
                   [["VCC", "3.3 V", "—", "1"],
                    ["LED (backlight)", "3.3 V", "—", "17"],
                    ["GND", "GND", "—", "9"],
                    ["CS", "SPI0 CE0", "GPIO8", "24"],
                    ["RESET", "reset", "GPIO25", "22"],
                    ["DC / RS", "data/command", "GPIO24", "18"],
                    ["SDI / MOSI", "SPI0 MOSI", "GPIO10", "19"],
                    ["SCK", "SPI0 SCLK", "GPIO11", "23"],
                    ["SDO / MISO", "SPI0 MISO", "GPIO9", "21"],
                    ["T_CS (touch, optional)", "SPI0 CE1", "GPIO7", "26"]],
                   [40*mm, 40*mm, 28*mm, 28*mm]))

story.append(Paragraph("D. Panic button + status LED", H2))
story.append(table(["Part", "Wiring", "BCM", "Pi physical pin"],
                   [["Panic button", "one leg → pin; other leg → GND (internal pull-up; press = LOW)", "GPIO26", "37"],
                    ["Status LED", "GPIO → 330 Ω → LED anode (+); cathode (−) → GND", "GPIO27", "13"]],
                   [26*mm, 86*mm, 24*mm, 24*mm]))

story.append(Paragraph("E. RTC battery", H2))
story.append(Paragraph("Plug the <b>ML2020</b> RTC battery into the Pi 5 <b>“BAT” (J5)</b> connector next "
                       "to the USB-C port. It is NOT on the GPIO header.", BODY))

story.append(Paragraph("F. Passive components (values · quantity · buy as)", H2))
story.append(table(["Item", "Exact value", "Qty", "Buy as"],
                   [["Resistor", "330 Ω (LED indicator + amp/general)", "×5", "1 × assorted 1/4 W 1% metal-film kit (~600 pcs) covers all values"],
                    ["Resistor", "1 kΩ (general)", "×5", "↑"],
                    ["Resistor", "4.7 kΩ (I²C pull-up backup)", "×5", "↑"],
                    ["Resistor", "10 kΩ (general)", "×5", "↑"],
                    ["Resistor", "100 kΩ (amp GAIN set, optional)", "×2", "↑"],
                    ["Capacitor", "0.1 µF (104) ceramic — decoupling", "×10", "1 × electrolytic + ceramic assortment kit"],
                    ["Capacitor", "100 µF / 16 V electrolytic", "×4", "↑"],
                    ["Capacitor", "470 µF / 16 V electrolytic", "×2", "↑"],
                    ["Capacitor", "1000 µF / 16 V electrolytic (amp VIN smoothing)", "×2", "↑"],
                    ["Indicator LED", "5 mm (red/green) + 330 Ω series resistor", "×5", "LED pack"]],
                   [24*mm, 64*mm, 12*mm, 60*mm]))

story.append(Paragraph("G. Used-pin map — nothing overlaps", H2))
story.append(Paragraph("Power: 3.3 V (pins 1,17) · 5 V (pin 2) · GND (pins 6,9,…). "
                       "I²S bell: <b>12, 35, 40</b>. SPI display: <b>19, 21, 23, 24, 26</b> + DC <b>18</b> "
                       "+ RESET <b>22</b>. Button: <b>37</b>. LED: <b>13</b>. "
                       "The bell’s I²S pins (12/35/40) are never used by the display, button or LED.", BODY))

# ── Engineering note: why the 3.5" HAT fails ────────────────────
story.append(Paragraph("H. Engineering clarification — why a 3.5\" RPi-LCD HAT FAILS in this project", H2))
warn = Table([[Paragraph(
    "The pictured <b>3.5\" RPi LCD</b> (480×320, ILI9486 + XPT2046) is a <b>full GPIO HAT</b>. "
    "It is the wrong choice here for four concrete reasons:", BODY)]],
    colWidths=[167*mm])
warn.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), WARN_BG),
                          ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#c62828")),
                          ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                          ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
story.append(warn)
story.append(Spacer(1, 4))
story.append(bullets([
    "<b>1. It covers the whole 40-pin header.</b> The HAT’s female connector sits on ALL 40 pins, so you "
    "physically cannot also connect the amplifier (5V/GND + GPIO18/19/21), the panic button (GPIO26) or the "
    "status LED (GPIO27). A wired breakout (like the 2.8\") leaves those pins reachable; a HAT does not.",
    "<b>2. GPIO18 backlight clash.</b> Most 3.5\" RPi-LCD HATs drive the LCD backlight on <b>GPIO18</b> — "
    "the exact pin the MAX98357A uses for the I²S <b>BCLK</b>. You cannot run the screen’s backlight and the "
    "bell at the same time; this clash is unresolvable even with a stacking header.",
    "<b>3. Pi 5 software.</b> The legacy SPI-framebuffer drivers (fbtft/fbcp) are broken on the Pi 5’s new "
    "DRM/KMS stack, so the HAT can’t show the desktop/web page (it’s “Pattern B” — custom Python only) and "
    "these boards are notoriously finicky to bring up on a Pi 5.",
    "<b>4. Size.</b> 3.5\" / 480×320 is ≈ a <b>palm</b> (~73 × 49 mm), not a hand. A true hand-sized board is "
    "<b>7\"</b>.",
]))
story.append(Paragraph("<b>Recommendation:</b> keep the <b>2.8\" wired breakout</b> (you choose its pins, "
                       "avoiding GPIO18/19/21, so the bell + button + LED keep working); or for a true "
                       "hand-sized screen use the <b>7\" Raspberry Pi Touch Display 2 (DSI)</b> — it connects "
                       "via the DSI ribbon, NOT the GPIO header, leaving the entire header free for the bell, "
                       "button and LED, and it shows the full web display with no extra code. "
                       "Do NOT use the 3.5\" HAT.", BODY))

out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "SmartBell_Wiring_Guide.pdf")
SimpleDocTemplate(out, pagesize=A4, leftMargin=14*mm, rightMargin=14*mm, topMargin=15*mm, bottomMargin=14*mm,
                  title="SmartBell Wiring Guide", author="SmartBell").build(story)
print("WROTE", out)
