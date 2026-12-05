import shutil
import os
import zipfile

unpacked_dir = "C:/Users/matt8/AppData/Local/Temp/claude/C--Users-matt8-aesop/53c25bc3-8613-4b36-96b9-47c26461f00e/scratchpad/deck-v2/unpacked"
output_path = "C:/Users/matt8/conductor3/demo/aesop-kernel-codal-20261029-v2.pptx"

# Change to the unpacked directory and create the zip
def zipdir(path, ziph):
    for root, dirs, files in os.walk(path):
        for file in files:
            file_path = os.path.join(root, file)
            arcname = os.path.relpath(file_path, path)
            ziph.write(file_path, arcname)

with zipfile.ZipFile(output_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
    zipdir(unpacked_dir, zipf)

print(f"Successfully created {output_path}")
