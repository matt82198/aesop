import re
import sys

if len(sys.argv) != 2:
    print("Usage: python swap_pptx_slides.py <path_to_presentation.xml>")
    sys.exit(1)

pres_path = sys.argv[1]

# Read presentation.xml
with open(pres_path, "r") as f:
    content = f.read()

# Find the sldIdLst section
sld_list_pattern = r'<p:sldIdLst>(.*?)</p:sldIdLst>'
match = re.search(sld_list_pattern, content)

if match:
    sld_list_content = match.group(1)
    # Extract all sldId entries
    sld_ids = re.findall(r'<p:sldId[^>]*>.*?</p:sldId>', sld_list_content)

    # Swap second (index 1) and third (index 2)
    sld_ids[1], sld_ids[2] = sld_ids[2], sld_ids[1]

    # Reconstruct the sldIdLst content
    new_sld_list_content = ''.join(sld_ids)

    # Replace in the original content
    new_content = content[:match.start(1)] + new_sld_list_content + content[match.end(1):]

    # Write back
    with open(pres_path, "w") as f:
        f.write(new_content)

    print("Successfully swapped slide 2 and 3 in presentation.xml")
else:
    print("ERROR: Could not find sldIdLst in presentation.xml")
    sys.exit(1)
