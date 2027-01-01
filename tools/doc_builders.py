#!/usr/bin/env python3
"""Reusable python-docx / python-pptx builders for TrustLogic deliverables.

Designed to run with the bundled workspace Python (python-docx, python-pptx, Pillow).
"""
from __future__ import annotations
from pathlib import Path

from docx import Document
from docx.shared import Pt, Cm, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT, WD_ALIGN_VERTICAL
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from pptx import Presentation
from pptx.util import Inches, Pt as PPt, Emu
from pptx.dml.color import RGBColor as PRGB
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from pptx.enum.shapes import MSO_SHAPE


# --------------------------------------------------------------------------- DOCX

def _set_run_font(run, ascii_font: str, east_font: str, size_pt: float, bold: bool | None = None, color=None):
    run.font.name = ascii_font
    rPr = run._element.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.append(rFonts)
    rFonts.set(qn("w:ascii"), ascii_font)
    rFonts.set(qn("w:hAnsi"), ascii_font)
    rFonts.set(qn("w:eastAsia"), east_font)
    run.font.size = Pt(size_pt)
    if bold is not None:
        run.bold = bold
    if color is not None:
        run.font.color.rgb = RGBColor(*color)


def _add_field(paragraph, instr: str):
    run = paragraph.add_run()
    fldChar1 = OxmlElement("w:fldChar")
    fldChar1.set(qn("w:fldCharType"), "begin")
    instrText = OxmlElement("w:instrText")
    instrText.set(qn("xml:space"), "preserve")
    instrText.text = instr
    fldChar2 = OxmlElement("w:fldChar")
    fldChar2.set(qn("w:fldCharType"), "separate")
    fldChar3 = OxmlElement("w:fldChar")
    fldChar3.set(qn("w:fldCharType"), "end")
    run._r.append(fldChar1)
    run._r.append(instrText)
    run._r.append(fldChar2)
    run._r.append(fldChar3)


def _shade_cell(cell, fill_hex: str):
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:fill"), fill_hex)
    tcPr.append(shd)


class DocBuilder:
    def __init__(self, title: str = "", thesis_mode: bool = False):
        self.doc = Document()
        self.thesis_mode = thesis_mode
        sec = self.doc.sections[0]
        sec.page_width = Cm(21.0)
        sec.page_height = Cm(29.7)
        sec.top_margin = Cm(2.54)
        sec.bottom_margin = Cm(2.54)
        sec.left_margin = Cm(3.0 if thesis_mode else 2.6)
        sec.right_margin = Cm(2.5)

        normal = self.doc.styles["Normal"]
        normal.font.name = "Times New Roman"
        normal.font.size = Pt(12 if thesis_mode else 11)
        normal._element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
        normal.paragraph_format.line_spacing = 1.5

        for lvl, (sz, ea) in {1: (16, "黑体"), 2: (14, "黑体"), 3: (12, "黑体")}.items():
            st = self.doc.styles[f"Heading {lvl}"]
            st.font.name = "Times New Roman"
            st.font.size = Pt(sz)
            st.font.bold = True
            st.font.color.rgb = RGBColor(0, 0, 0)
            st._element.rPr.rFonts.set(qn("w:eastAsia"), ea)
            st.paragraph_format.space_before = Pt(12)
            st.paragraph_format.space_after = Pt(6)

        # Footer page number field
        footer = sec.footer
        p = footer.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _add_field(p, "PAGE")
        for r in p.runs:
            _set_run_font(r, "Times New Roman", "宋体", 9)

    def cover(self, school_line: str, title: str, subtitle: str, meta_lines: list[str]):
        p0 = self.doc.add_paragraph()
        p0.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p0.paragraph_format.space_before = Pt(24)
        r0 = p0.add_run(school_line)
        _set_run_font(r0, "Times New Roman", "黑体", 22, True)
        p1 = self.doc.add_paragraph()
        p1.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p1.paragraph_format.space_before = Pt(38)
        r1 = p1.add_run(title)
        _set_run_font(r1, "Times New Roman", "黑体", 22, True)
        if subtitle:
            p2 = self.doc.add_paragraph()
            p2.alignment = WD_ALIGN_PARAGRAPH.CENTER
            r2 = p2.add_run(subtitle)
            _set_run_font(r2, "Times New Roman", "宋体", 14)
        p3 = self.doc.add_paragraph()
        p3.paragraph_format.space_before = Pt(42)
        for ln in meta_lines:
            pm = self.doc.add_paragraph()
            pm.alignment = WD_ALIGN_PARAGRAPH.CENTER
            pm.paragraph_format.line_spacing = 1.45
            rm = pm.add_run(ln)
            _set_run_font(rm, "Times New Roman", "宋体", 14)
        self.doc.add_page_break()

    def toc_page(self):
        h = self.doc.add_paragraph()
        h.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = h.add_run("目  录")
        _set_run_font(r, "Times New Roman", "黑体", 16, True)
        p = self.doc.add_paragraph()
        _add_field(p, 'TOC \\o "1-3" \\h \\z \\u')
        note = self.doc.add_paragraph("（提示：在 Microsoft Word 中打开后全选并按 F9，可自动更新生成目录页码。）")
        note.alignment = WD_ALIGN_PARAGRAPH.CENTER
        for rr in note.runs:
            _set_run_font(rr, "Times New Roman", "宋体", 9.5, color=(100, 100, 100))
        self.doc.add_page_break()

    def h1(self, text: str, page_break_before: bool = True):
        if page_break_before:
            self.doc.add_page_break()
        p = self.doc.add_heading(level=1)
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER if self.thesis_mode else WD_ALIGN_PARAGRAPH.LEFT
        r = p.add_run(text)
        _set_run_font(r, "Times New Roman", "黑体", 16, True)

    def h2(self, text: str):
        p = self.doc.add_heading(level=2)
        r = p.add_run(text)
        _set_run_font(r, "Times New Roman", "黑体", 14, True)

    def h3(self, text: str):
        p = self.doc.add_heading(level=3)
        r = p.add_run(text)
        _set_run_font(r, "Times New Roman", "黑体", 12, True)

    def p(self, text: str, indent: bool = True, bold: bool = False, align: str | None = None):
        par = self.doc.add_paragraph()
        par.paragraph_format.line_spacing = 1.5
        if indent:
            par.paragraph_format.first_line_indent = Pt(24 if self.thesis_mode else 22)
        if align == "center":
            par.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = par.add_run(text.replace("`", ""))
        _set_run_font(r, "Times New Roman", "宋体", 12 if self.thesis_mode else 11, bold)

    def bullet(self, text: str):
        par = self.doc.add_paragraph(style="List Bullet")
        par.paragraph_format.line_spacing = 1.4
        r = par.add_run(text)
        _set_run_font(r, "Times New Roman", "宋体", 11.5 if self.thesis_mode else 11)

    def code(self, text: str):
        for line in text.splitlines():
            par = self.doc.add_paragraph()
            par.paragraph_format.space_before = Pt(0)
            par.paragraph_format.space_after = Pt(0)
            par.paragraph_format.line_spacing = 1.1
            par.paragraph_format.left_indent = Cm(0.8)
            r = par.add_run(line if line else " ")
            _set_run_font(r, "Consolas", "宋体", 9.5)

    def table(self, headers: list[str], rows: list[list], caption: str | None = None, col_widths_cm: list[float] | None = None):
        if caption:
            pc = self.doc.add_paragraph()
            pc.alignment = WD_ALIGN_PARAGRAPH.CENTER
            rc = pc.add_run(caption)
            _set_run_font(rc, "Times New Roman", "黑体", 10.5, True)
        tbl = self.doc.add_table(rows=1 + len(rows), cols=len(headers))
        tbl.style = "Table Grid"
        tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        for j, h in enumerate(headers):
            cell = tbl.cell(0, j)
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            _shade_cell(cell, "DCE6F1")
            p = cell.paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            r = p.add_run(str(h))
            _set_run_font(r, "Times New Roman", "黑体", 10, True)
        for i, row in enumerate(rows):
            for j in range(len(headers)):
                val = (str(row[j]) if j < len(row) else "").replace("`", "")
                cell = tbl.cell(i + 1, j)
                cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
                p = cell.paragraphs[0]
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                r = p.add_run(val)
                _set_run_font(r, "Times New Roman", "宋体", 10)
        if col_widths_cm:
            for j, w in enumerate(col_widths_cm):
                for i in range(len(tbl.rows)):
                    tbl.cell(i, j).width = Cm(w)
        sp = self.doc.add_paragraph()
        sp.paragraph_format.space_before = Pt(2)
        sp.paragraph_format.space_after = Pt(2)

    def figure(self, img_path: str, caption: str, width_cm: float = 14.8):
        p = self.doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run()
        r.add_picture(str(img_path), width=Cm(width_cm))
        pc = self.doc.add_paragraph()
        pc.alignment = WD_ALIGN_PARAGRAPH.CENTER
        rc = pc.add_run(caption)
        _set_run_font(rc, "Times New Roman", "黑体", 10.5, True)

    def render_blocks(self, blocks: list):
        for blk in blocks:
            kind = blk[0]
            if kind == "h1":
                self.h1(blk[1])
            elif kind == "h1_nobreak":
                self.h1(blk[1], page_break_before=False)
            elif kind == "h2":
                self.h2(blk[1])
            elif kind == "h3":
                self.h3(blk[1])
            elif kind == "p":
                self.p(blk[1])
            elif kind == "p_noindent":
                self.p(blk[1], indent=False)
            elif kind == "b":
                self.bullet(blk[1])
            elif kind == "code":
                self.code(blk[1])
            elif kind == "table":
                # (table, headers, rows, caption)
                cap = blk[3] if len(blk) > 3 else None
                self.table(blk[1], blk[2], caption=cap)
            elif kind == "fig":
                self.figure(blk[1], blk[2])
        return self

    def save(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.doc.save(str(path))


def blocks_to_md(blocks: list) -> str:
    lines = []
    for blk in blocks:
        kind = blk[0]
        if kind in ("h1", "h1_nobreak"):
            lines += [f"# {blk[1]}", ""]
        elif kind == "h2":
            lines += [f"## {blk[1]}", ""]
        elif kind == "h3":
            lines += [f"### {blk[1]}", ""]
        elif kind in ("p", "p_noindent"):
            lines += [blk[1], ""]
        elif kind == "b":
            lines += [f"- {blk[1]}"]
        elif kind == "code":
            lines += ["```text", blk[1], "```", ""]
        elif kind == "table":
            cap = blk[3] if len(blk) > 3 else ""
            if cap:
                lines += [f"**{cap}**", ""]
            hdr = blk[1]
            lines.append("| " + " | ".join(str(x) for x in hdr) + " |")
            lines.append("|" + "|".join(["---"] * len(hdr)) + "|")
            for r in blk[2]:
                lines.append("| " + " | ".join(str(x).replace("\n", "<br>") for x in r) + " |")
            lines.append("")
        elif kind == "fig":
            lines += [f"![{blk[2]}]({blk[1]})", "", f"*{blk[2]}*", ""]
    return "\n".join(lines)


# --------------------------------------------------------------------------- PPTX

NAVY_BG = PRGB(15, 23, 42)
NAVY_CARD = PRGB(30, 41, 59)
ACCENT_CYAN = PRGB(34, 211, 238)
ACCENT_BLUE = PRGB(59, 130, 246)
TEXT_WHITE = PRGB(241, 245, 249)
TEXT_MUTED = PRGB(148, 163, 184)
GREEN_OK = PRGB(52, 211, 153)
AMBER_WARN = PRGB(251, 191, 36)


def _set_ppt_font(run, size_pt: float, bold: bool = False, color=TEXT_WHITE):
    run.font.name = "微软雅黑"
    run.font.size = PPt(size_pt)
    run.font.bold = bold
    run.font.color.rgb = color
    # East Asian font binding for PowerPoint XML
    rPr = run._r.get_or_add_rPr()
    ea = rPr.find(qn("a:ea"))
    if ea is None:
        ea = OxmlElement("a:ea")
        rPr.append(ea)
    ea.set("typeface", "微软雅黑")


class PptBuilder:
    def __init__(self):
        self.prs = Presentation()
        self.prs.slide_width = Inches(13.333)
        self.prs.slide_height = Inches(7.5)
        self._slide_no = 0

    def _new_slide(self, title: str | None = None, subtitle: str | None = None):
        self._slide_no += 1
        slide = self.prs.slides.add_slide(self.prs.slide_layouts[6])
        bg = slide.background.fill
        bg.solid()
        bg.fore_color.rgb = NAVY_BG

        # Top accent bar
        bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, self.prs.slide_width, Inches(0.08))
        bar.fill.solid()
        bar.fill.fore_color.rgb = ACCENT_CYAN
        bar.line.fill.background()

        # Footer
        fb = slide.shapes.add_textbox(Inches(0.5), Inches(7.05), Inches(10), Inches(0.35))
        tf = fb.text_frame
        p = tf.paragraphs[0]
        r = p.add_run(); r.text = "TrustLogic · 受限嵌入式逻辑生成与安全下发执行系统"
        _set_ppt_font(r, 10, color=TEXT_MUTED)

        nb = slide.shapes.add_textbox(Inches(12.0), Inches(7.0), Inches(0.9), Inches(0.4))
        np_ = nb.text_frame.paragraphs[0]
        np_.alignment = PP_ALIGN.RIGHT
        nr = np_.add_run(); nr.text = f"{self._slide_no:02d}"
        _set_ppt_font(nr, 11, bold=True, color=ACCENT_CYAN)

        if title:
            tb = slide.shapes.add_textbox(Inches(0.5), Inches(0.28), Inches(12.2), Inches(0.7))
            tf = tb.text_frame
            p = tf.paragraphs[0]
            r = p.add_run(); r.text = title
            _set_ppt_font(r, 28, bold=True, color=TEXT_WHITE)
            if subtitle:
                st = slide.shapes.add_textbox(Inches(0.52), Inches(0.98), Inches(12.0), Inches(0.4))
                sr = st.text_frame.paragraphs[0].add_run(); sr.text = subtitle
                _set_ppt_font(sr, 13, color=ACCENT_CYAN)
        return slide

    def title_slide(self, title: str, subtitle: str, meta: list[str]):
        slide = self._new_slide()
        # Decorative accent strip
        s = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0.7), Inches(2.0), Inches(0.12), Inches(2.2))
        s.fill.solid()
        s.fill.fore_color.rgb = ACCENT_CYAN
        s.line.fill.background()

        tb = slide.shapes.add_textbox(Inches(1.05), Inches(1.95), Inches(11.5), Inches(1.8))
        tf = tb.text_frame
        tf.word_wrap = True
        p = tf.paragraphs[0]
        r = p.add_run(); r.text = title
        _set_ppt_font(r, 36, bold=True, color=TEXT_WHITE)

        st = slide.shapes.add_textbox(Inches(1.05), Inches(3.55), Inches(11.0), Inches(0.7))
        sr = st.text_frame.paragraphs[0].add_run(); sr.text = subtitle
        _set_ppt_font(sr, 20, bold=False, color=ACCENT_CYAN)

        mb = slide.shapes.add_textbox(Inches(1.05), Inches(4.9), Inches(10.0), Inches(1.5))
        tfm = mb.text_frame
        for i, m in enumerate(meta):
            pp = tfm.paragraphs[0] if i == 0 else tfm.add_paragraph()
            pp.space_after = PPt(6)
            rr = pp.add_run(); rr.text = m
            _set_ppt_font(rr, 15, color=TEXT_MUTED)
        return slide

    def add_bullets_box(self, slide, x: float, y: float, w: float, h: float, items: list[str],
                        font_size: float = 18, title: str | None = None, accent=ACCENT_CYAN):
        card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
        card.fill.solid()
        card.fill.fore_color.rgb = NAVY_CARD
        card.line.color.rgb = PRGB(51, 65, 85)
        card.line.width = PPt(1)

        tb = slide.shapes.add_textbox(Inches(x + 0.22), Inches(y + 0.14), Inches(w - 0.44), Inches(h - 0.28))
        tf = tb.text_frame
        tf.word_wrap = True
        first = True
        if title:
            p = tf.paragraphs[0]
            r = p.add_run(); r.text = title
            _set_ppt_font(r, font_size + 2, bold=True, color=accent)
            p.space_after = PPt(8)
            first = False
        for it in items:
            p = tf.paragraphs[0] if first else tf.add_paragraph()
            first = False
            p.space_after = PPt(6)
            r = p.add_run(); r.text = "▸ " + it
            _set_ppt_font(r, font_size, bold=False, color=TEXT_WHITE)
        return card

    def bullets_slide(self, title: str, items: list[str], subtitle: str | None = None, font_size: float = 19,
                      right_items: list[str] | None = None, right_title: str | None = None):
        slide = self._new_slide(title, subtitle)
        if right_items is None:
            self.add_bullets_box(slide, 0.55, 1.45, 12.2, 5.35, items, font_size=font_size)
        else:
            self.add_bullets_box(slide, 0.55, 1.45, 5.95, 5.35, items, font_size=font_size - 1)
            self.add_bullets_box(slide, 6.8, 1.45, 5.95, 5.35, right_items, font_size=font_size - 1,
                                 title=right_title, accent=ACCENT_BLUE)
        return slide

    def kpis_slide(self, title: str, kpis: list[tuple[str, str, str]], bottom_notes: list[str] | None = None,
                   subtitle: str | None = None):
        """kpis: list of (big_value, label, sub_note), up to 4 cards."""
        slide = self._new_slide(title, subtitle)
        n = len(kpis)
        gap = 0.25
        w = (12.2 - gap * (n - 1)) / n
        for i, (val, lab, note) in enumerate(kpis):
            x = 0.55 + i * (w + gap)
            card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(x), Inches(1.55), Inches(w), Inches(2.35))
            card.fill.solid()
            card.fill.fore_color.rgb = NAVY_CARD
            card.line.color.rgb = ACCENT_CYAN
            card.line.width = PPt(1.2)
            tb = slide.shapes.add_textbox(Inches(x + 0.15), Inches(1.7), Inches(w - 0.3), Inches(2.1))
            tf = tb.text_frame
            tf.word_wrap = True
            p1 = tf.paragraphs[0]
            p1.alignment = PP_ALIGN.CENTER
            r1 = p1.add_run(); r1.text = val
            _set_ppt_font(r1, 34 if len(val) <= 8 else 28, bold=True, color=GREEN_OK)
            p2 = tf.add_paragraph()
            p2.alignment = PP_ALIGN.CENTER
            p2.space_before = PPt(8)
            r2 = p2.add_run(); r2.text = lab
            _set_ppt_font(r2, 15, bold=True, color=TEXT_WHITE)
            if note:
                p3 = tf.add_paragraph()
                p3.alignment = PP_ALIGN.CENTER
                r3 = p3.add_run(); r3.text = note
                _set_ppt_font(r3, 11, color=TEXT_MUTED)
        if bottom_notes:
            self.add_bullets_box(slide, 0.55, 4.2, 12.2, 2.55, bottom_notes, font_size=16, title="结论与证据要点")
        return slide

    def image_slide(self, title: str, img_path: str | Path, caption: str | None = None,
                    side_bullets: list[str] | None = None, image_w: float | None = None):
        slide = self._new_slide(title)
        img_path = Path(img_path)
        if side_bullets is not None:
            w = image_w or 7.6
            slide.shapes.add_picture(str(img_path), Inches(0.45), Inches(1.55), width=Inches(w))
            self.add_bullets_box(slide, 0.55 + w, 1.55, 12.3 - w, 5.2, side_bullets, font_size=16)
        else:
            w = image_w or 11.6
            pic = slide.shapes.add_picture(str(img_path), Inches((13.333 - w) / 2), Inches(1.45), width=Inches(w))
            if pic.height > Inches(5.2):
                # Scale by height instead to prevent overflow beyond footer
                slide.shapes._spTree.remove(pic._element)
                pic = slide.shapes.add_picture(str(img_path), Inches(0.5), Inches(1.35), height=Inches(5.2))
                pic.left = int((self.prs.slide_width - pic.width) / 2)
            if caption:
                cb = slide.shapes.add_textbox(Inches(0.5), Inches(6.62), Inches(12.3), Inches(0.4))
                p = cb.text_frame.paragraphs[0]
                p.alignment = PP_ALIGN.CENTER
                r = p.add_run(); r.text = caption
                _set_ppt_font(r, 12, color=TEXT_MUTED)
        return slide

    def table_slide(self, title: str, headers: list[str], rows: list[list], col_widths_in: list[float] | None = None,
                    note_bullets: list[str] | None = None, font_size: float = 14):
        slide = self._new_slide(title)
        tbl_h = 1.0 + 0.52 * len(rows)
        if note_bullets:
            tbl_h = min(tbl_h, 3.6)
        x0, y0 = 0.5, 1.45
        total_w = sum(col_widths_in) if col_widths_in else 12.3
        shape = slide.shapes.add_table(len(rows) + 1, len(headers), Inches(x0), Inches(y0), Inches(total_w), Inches(tbl_h))
        tbl = shape.table
        if col_widths_in:
            for j, cw in enumerate(col_widths_in):
                tbl.columns[j].width = Inches(cw)
        for j, h in enumerate(headers):
            cell = tbl.cell(0, j)
            cell.fill.solid()
            cell.fill.fore_color.rgb = PRGB(30, 64, 175)
            p = cell.text_frame.paragraphs[0]
            p.alignment = PP_ALIGN.CENTER
            r = p.add_run(); r.text = str(h)
            _set_ppt_font(r, font_size, bold=True, color=TEXT_WHITE)
        for i, row in enumerate(rows):
            for j, v in enumerate(row):
                cell = tbl.cell(i + 1, j)
                cell.fill.solid()
                cell.fill.fore_color.rgb = NAVY_CARD if i % 2 == 0 else PRGB(22, 32, 52)
                p = cell.text_frame.paragraphs[0]
                p.alignment = PP_ALIGN.CENTER
                r = p.add_run(); r.text = str(v)
                _set_ppt_font(r, font_size - 0.5, bold=(i == 0), color=GREEN_OK if (j == 0 and i == 0) else TEXT_WHITE)
        if note_bullets:
            self.add_bullets_box(slide, 0.5, 5.35, 12.3, 1.55, note_bullets, font_size=14)
        return slide

    def grid_images_slide(self, title: str, items: list[tuple[str, str]]):
        """items: list of (img_path, label) - 4 images in 2x2."""
        slide = self._new_slide(title)
        positions = [(0.5, 1.35), (6.85, 1.35), (0.5, 4.25), (6.85, 4.25)]
        for (p, lab), (x, y) in zip(items, positions):
            slide.shapes.add_picture(p, Inches(x), Inches(y), width=Inches(5.95))
            lb = slide.shapes.add_textbox(Inches(x), Inches(y + 2.55), Inches(5.95), Inches(0.3))
            pp = lb.text_frame.paragraphs[0]
            pp.alignment = PP_ALIGN.CENTER
            rr = pp.add_run(); rr.text = lab
            _set_ppt_font(rr, 11, color=ACCENT_CYAN)
        return slide

    def pair_images_slide(self, title: str, items: list[tuple[str, str]], note_items: list[str] | None = None):
        """2 landscape images side by side with non-overlapping labels and bottom note card."""
        slide = self._new_slide(title)
        positions = [0.55, 6.8]
        for (p, lab), x in zip(items[:2], positions):
            pic = slide.shapes.add_picture(p, Inches(x), Inches(1.45), width=Inches(5.95))
            if pic.height > Inches(3.45):
                slide.shapes._spTree.remove(pic._element)
                pic = slide.shapes.add_picture(p, Inches(x), Inches(1.45), height=Inches(3.45))
                pic.left = Inches(x + (5.95 - pic.width.inches) / 2)
            lb = slide.shapes.add_textbox(Inches(x), Inches(4.98), Inches(5.95), Inches(0.35))
            pp = lb.text_frame.paragraphs[0]
            pp.alignment = PP_ALIGN.CENTER
            rr = pp.add_run(); rr.text = lab
            _set_ppt_font(rr, 11, bold=True, color=ACCENT_CYAN)
        if note_items:
            self.add_bullets_box(slide, 0.55, 5.45, 12.2, 1.45, note_items, font_size=14)
        return slide

    def save(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.prs.save(str(path))
