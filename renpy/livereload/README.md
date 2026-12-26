# Live reload

Applies script edits to a running game. It's used when autoreload is on and `config.live_reload` is true, which
`renpy.livereload.active()` checks.

## From a saved file to a new frame

1. `watch.py` reports the file. It uses inotify, and the thread in `renpy/loader.py` checks files at intervals on
   other systems, or when inotify misses a change. A reported change interrupts these checks.
2. `loader.check_autoreload` runs between frames, and passes edited scripts to `livereload.update`.
3. `edit.prepare` compares the text with the text the running script came from. It finds the smallest run of whole
   statements that contains the change, then parses and compiles those. Nothing in the running game changes until every
   edited file has been prepared, so an error leaves the game as it was.
4. `edit.commit` puts the new statements into the script.
5. `definitions.apply` runs the init-time statements that changed, and those that use what they define. `removal.py`
   undoes statements that are gone.
6. `catchup.start` rolls back to the first statement that changed, and runs from there to the current one.
7. `livereload.idle` does the rest once nothing has been edited for half a second. This includes garbage collection,
   which takes longer than an edit.

`edit.NeedsReload` can be raised at steps 3 and 5. The caller then does a full reload. `edit.EditError` holds messages
to show the developer.

## Names

Contexts, return stacks, rollback and saves refer to statements by name, so an edit has to keep names. New statements
are matched with the ones they replace in `match_statements`, first by content, then by `diff_info`, and then by kind.
A statement takes the name of the one it's matched with. `Update.moved` leads from the names of removed statements to the statements in their place.

`compiled.py` writes `.rpyc` files with the names the running script uses. It does this before a save or a full
reload, since names that only exist in memory would be lost.

## Finding what uses a definition

`definitions.py` indexes the words in each init-time statement. A changed variable runs every statement with that word
in it, and what those define is then looked for in turn. A match that only looks like a use costs time, and doesn't
change the result.

Functions and classes are changed in place, as the game can hold references to them.

Style statements can't be undone one at a time. The styles are restored to their state at the end of init, and the
style statements that run after that are applied again. If Python changed a style during init, its order can't be
repeated, and the game is reloaded.

## Catching up

Each rollback entry has a trace of the statements that ran in it, kept in `renpy.session`. Traces are recorded in
developer mode, before autoreload is turned on. Entries from a save made in another session have none, so `infer_trace`
follows the script from one entry to the next. `find_entry` returns the first entry whose trace has an edited
statement. After the rollback, `catchup.answer` gives interactions their recorded
results from the forward log, up to the statement the game was at. Sounds don't play, and transitions are skipped
except for an edited one.

A warp gets a rollback entry, with the statements it ran as the trace. Returning to that entry runs the warp again.
`warp.mend_path` fits the earlier path to the edited script, as finding a path means looking at every statement.

## Full reloads

A full reload runs all init code again. `renpy.session` holds what's kept over it:

- `scripts.py` keeps the statements of scripts whose files haven't changed, or were only changed by live edits. A
  `KeptScript` also has a copy of the fields that running the game can change, and puts them back before the
  statements are used again. Python that changes statements itself would go unnoticed, so all scripts are read again
  when the game's Python contains `renpy.ast` or `game.script`.
- `screens.py` keeps the analysis of screens. A screen is analyzed again when the names of constants have changed, or
  a screen it uses is a different one. Constants are always evaluated again, and ATL is analyzed again when it's first
  used.
- `slast.compiled_exprs` has the bytecode of screen expressions, by the AST nodes they were compiled from.
- The game's state stays in `renpy.session`, and isn't written to a save slot.
- The objects of the last run are freed once the game is shown.
- `images.py` decodes the images on the screen in threads, while the scripts load.
- `renpy/audio/audio.py` leaves the audio device open. It's opened again if its settings change.
- The compile and analysis caches stay in memory, and are saved once the game is idle.

The `.rpyc` of a script with live edits is written at the next save. A reload before that keeps the running statements,
or takes the names from them if the file has changed since.

To check a change here, compare the statements, screens, styles and stores after a reload with those of a game that
was started again.

## Tests

`testcases/pytests/test_livereload*.py` load a script from disk without a window, using the `load_script` fixture. An
edited script has to match the script that loading the edited file gives.
