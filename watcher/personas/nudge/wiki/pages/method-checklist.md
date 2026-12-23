# method-checklist
How a request with several parts is kept complete.

- Agent starts a request with more than one part -> put every part on the board first (`watcher.py pm add`, `pm spec`), one line per thing asked, each with the proof that will show it works. (from the kit, references/patterns.md)
- Agent says a part is done -> close it only when its proof exists and was looked at. Parts that already worked stay on the list and are checked again at the end. (from the kit, references/patterns.md)
