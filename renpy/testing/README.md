# Testing API

Test tools can inspect and control a running game over HTTP, from Python, or with commands.

## Starting a game

```bash
# With the HTTP API at http://localhost:8080
./renpy.sh mygame http_server

# Without a window or sound
./renpy.sh mygame http_server --headless --port 8081
```

Headless mode still draws on the GPU, so screenshots show what a player would see.

`http_server` prints errors and quits. To see the usual error screen instead, use `./renpy.sh mygame run --http-port 8080`.
The launcher starts projects this way when its API server preference is on.

## HTTP API

A running game describes its API at `/docs` and `/openapi.json`.

| Method | Path | Parameters | |
| --- | --- | --- | --- |
| GET | `/api/status` | | The current label. Also answers while the game is busy. |
| GET | `/api/state` | | The label, variables, scene, dialogue, choices, context and rollback |
| GET | `/api/variables` | | The game's variables and the preferences |
| GET | `/api/scene` | | Shown images, screens and audio |
| GET | `/api/dialogue` | | The current statement, and the last dialogue |
| GET | `/api/choices` | | The choices of the menu that is shown |
| GET | `/api/interactables` | | What can be focused, with its position and text |
| GET | `/api/image-attributes` | `tag` | The attributes of an image tag |
| GET | `/api/behind-tags` | `exclude` | The tags that an image can be shown behind |
| GET | `/api/saves` | | The save slots in use |
| GET | `/api/export` | | The variables that a save would hold |
| GET | `/api/screenshot` | | A PNG file |
| POST | `/api/advance` | | Continue from dialogue or a pause |
| POST | `/api/rollback` | `steps` (default 1) | Roll back |
| POST | `/api/choice` | `choice` | Pick a choice by index or text, or press the button with a text |
| POST | `/api/jump` | `label` | Jump to a label |
| POST | `/api/variable` | `name`, `value` | Set a variable. The name can contain dots. |
| POST | `/api/save` | `slot` | Save. Without a slot, the save is deleted when the game quits. |
| POST | `/api/load` | `slot` | Load a save |
| POST | `/api/click` | `x`, `y`, `button` | Click at a position in the game's coordinates |
| POST | `/api/key` | `key` | Press a key, given as a pygame constant |

GET parameters go in the query, and POST parameters in a JSON object:

```bash
curl http://localhost:8080/api/state
curl http://localhost:8080/api/choice -d '{"choice": "Go left"}'
```

POST requests answer with `{"success": false}` when the game can't do something, such as jumping to a label that doesn't
exist. Errors have the form `{"error": "...", "code": 400}`. A game that doesn't respond within five seconds gives 503.

The API refuses requests that come from websites. Anyone who can reach its port controls the game, so only use another
`--host` than `localhost` on a network you trust.

## Commands

```bash
# Play the game, picking the first choice of each menu
./renpy.sh mygame autotest --auto-advance --steps 500 --output results.json

# Run a test script while the game runs
./renpy.sh mygame autotest --headless --script test.py

# Inspect or save a game that runs with the API
./renpy.sh mygame inspect --port 8080 --all
./renpy.sh mygame save_state checkpoint --port 8080 --export

# Start the game from a save
./renpy.sh mygame load_state checkpoint
```

`autotest` turns autosaving off, and exits with status 1 when the game or the script raises an exception.

## Python

These functions work in the game and in `autotest` scripts:

```python
renpy.testing_advance_dialogue()

if renpy.testing_get_choices():
    renpy.testing_select_choice(0)

assert renpy.testing_get_variables()["coins"] == 15
```

`renpy.testing_interface()` returns an object that can do everything the HTTP API can. Its functions raise
`renpy.renpy.remote.GameBusy` when the game doesn't respond.

`example_test.py` plays a game over HTTP.
