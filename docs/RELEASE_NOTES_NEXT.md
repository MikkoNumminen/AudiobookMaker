This update fixes several problems. The app no longer updates itself every time it starts, the Start-menu shortcut no longer disappears after an update, one problem passage no longer stops a whole conversion, and Continue now really continues an interrupted conversion instead of starting over. Press Update to get it; no Repair is needed.

### The app updated itself every time it started

This could happen if AudiobookMaker was installed in a folder whose name has letters like ä or ö. An older update put a second copy of the app into a new folder with a garbled name, for example "├ûljyv├ñrit" instead of "Öljyvärit". The copy you start kept updating into that folder, so the next start offered the same update again.

This update goes back into the folder you actually use, and the copy in the garbled folder can no longer be started by accident. During this one update Windows may show a message that it cannot find AudiobookMaker.exe. Click OK; the app starts from the right folder. Audiobooks saved in the garbled folder are not touched, and you can still find them there.

The Start-menu shortcut also kept disappearing after each update. The app mistook it for a broken shortcut. It no longer does.

### One problem passage no longer stops a whole conversion

A very short heading, such as a single letter or number, could make the voice engine fail and end the conversion, even many hours in. Such headings are now read normally. If a passage still cannot be read, the conversion finishes anyway, leaves a short silence there, and the log names that passage when the conversion is done. Converting the same file again tries only those passages again.

### Continue really continues

A Word document got a new work folder every time it was converted, so Continue could not find the parts already made and started from the beginning. The work folder is now the same every time, so an interrupted conversion picks up where it stopped. Parts made by earlier versions are found and reused. If nothing can be reused, the log says so instead of claiming to continue. A rare case where Continue failed with "text file not found" is also fixed.

Earlier versions left folders named "tmp" plus eight letters and digits in the output folder. They hold the work files of past conversions and can take a lot of disk space. The app no longer creates them and does not delete them for you. Once you have nothing left to continue, you can delete them by hand.
