#!/usr/bin/env python3
import sys
from pptx import Presentation

sys.stdout.reconfigure(encoding='utf-8')

deck = Presentation('C:/Users/matt8/conductor3/demo/aesop-kernel-codal-20261029-v1.pptx')

print(f"Total slides: {len(deck.slides)}\n")

for i, slide in enumerate(deck.slides, 1):
    print(f"SLIDE {i}:")

    # Get text content
    for shape in slide.shapes:
        if hasattr(shape, "text") and shape.text.strip():
            print(f"  {shape.text[:100]}")

    # Check notes
    notes_slide = slide.notes_slide
    if notes_slide and notes_slide.notes_text_frame:
        notes_text = notes_slide.notes_text_frame.text.strip()
        if notes_text:
            print(f"  NOTES: {notes_text[:100]}")
    print()
