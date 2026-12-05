#!/usr/bin/env python3
"""Extract slide formatting and layout information from PPTX."""
import sys
from pptx import Presentation
from pptx.util import Inches, Pt

def analyze_deck(pptx_path):
    """Analyze slide formatting and layout."""
    prs = Presentation(pptx_path)

    for i, slide in enumerate(prs.slides, 1):
        print(f"\n=== SLIDE {i} ===")
        print(f"Slide dimensions: {prs.slide_width.inches:.1f}\" x {prs.slide_height.inches:.1f}\"")

        for shape_idx, shape in enumerate(slide.shapes):
            print(f"\nShape {shape_idx}: {shape.name}")
            print(f"  Type: {shape.shape_type}")
            print(f"  Position: ({shape.left.inches:.2f}\", {shape.top.inches:.2f}\")")
            print(f"  Size: {shape.width.inches:.2f}\" x {shape.height.inches:.2f}\"")

            # Check for text overflow
            if hasattr(shape, 'text_frame'):
                text_frame = shape.text_frame
                text_len = len(shape.text)
                print(f"  Text length: {text_len} chars")
                print(f"  Word wrap: {text_frame.word_wrap}")
                print(f"  Margin: L={text_frame.margin_left}, R={text_frame.margin_right}")

                # Check font sizes
                for para_idx, paragraph in enumerate(text_frame.paragraphs):
                    level = paragraph.level
                    for run in paragraph.runs:
                        if run.font.size:
                            print(f"  Para {para_idx}, Level {level}: {run.font.size.pt}pt, Bold={run.font.bold}, Color={run.font.color.rgb if hasattr(run.font.color, 'rgb') else 'N/A'}")
                    if paragraph.text.strip():
                        preview = paragraph.text[:60].replace('\n', '\\n')
                        print(f"    Text: {preview}...")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: deck_audit_helper.py deck.pptx")
        sys.exit(1)
    analyze_deck(sys.argv[1])
