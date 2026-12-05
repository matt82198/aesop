#!/usr/bin/env python3
import sys
from pptx import Presentation

# Set UTF-8 encoding for output
sys.stdout.reconfigure(encoding='utf-8')

# Open the original deck
deck = Presentation('C:/Users/matt8/conductor3/demo/aesop-kernel-codal-20261029-v1.pptx')

# Get all slides and find the receipts-tamper slide
for i, slide in enumerate(deck.slides, 1):
    print(f"\n=== SLIDE {i} ===")

    # Get slide title/text
    texts = []
    for shape in slide.shapes:
        if hasattr(shape, "text"):
            if shape.text.strip():
                texts.append(shape.text)
                print(f"Text: {shape.text}")

    # Get notes
    notes_slide = slide.notes_slide
    if notes_slide and notes_slide.notes_text_frame:
        notes_text = notes_slide.notes_text_frame.text
        if notes_text.strip():
            print(f"Notes: {notes_text}")

    # Check if this is the receipts-tamper slide
    slide_text = ' '.join(texts)
    if 'receipt' in slide_text.lower() or 'tamper' in slide_text.lower():
        print(f"\n>>> THIS IS THE RECEIPTS-TAMPER SLIDE <<<")
