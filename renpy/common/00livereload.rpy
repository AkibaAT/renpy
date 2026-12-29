# Copyright 2026 Akiba <dev@akiba.at>
#
# Permission is hereby granted, free of charge, to any person
# obtaining a copy of this software and associated documentation files
# (the "Software"), to deal in the Software without restriction,
# including without limitation the rights to use, copy, modify, merge,
# publish, distribute, sublicense, and/or sell copies of the Software,
# and to permit persons to whom the Software is furnished to do so,
# subject to the following conditions:
#
# The above copyright notice and this permission notice shall be
# included in all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
# EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
# MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
# NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE
# LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
# OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION
# WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

# This contains the notice shown when an edit can't be applied to the game.

init -1500 python in _live_reload:
    # Do not participate in saves.
    _constant = True

    import re

    def find_location(errors):
        """
        Returns the first (filename, line) mentioned in `errors`, or None.
        """

        for message in errors:
            match = re.search(r'File "(.+?)", line (\d+)', message)
            if match:
                return match.group(1), int(match.group(2))
        return None

    def open_editor(errors):
        """
        Opens the script at the line the first located message is about.
        """

        location = find_location(errors)
        if location is not None:
            renpy.launch_editor([location[0]], location[1])

init -1500:

    screen _live_reload_errors():
        layer config.interface_layer
        zorder 1100

        $ errors = renpy.livereload.errors

        if errors:
            $ has_location = _live_reload.find_location(errors) is not None
            button:
                style "empty"
                background "#400e"
                hover_background "#600e"
                xfill True
                padding (gui._scale(15), gui._scale(10))
                action (Function(_live_reload.open_editor, errors) if has_location else None)

                has vbox:
                    spacing gui._scale(5)

                text _("The last edit has an error:"):
                    style "_default"
                    color "#fcc"
                    size gui._scale(18)

                for i in errors[:3]:
                    text i:
                        style "_default"
                        color "#fff"
                        size gui._scale(16)
                        substitute False
                        safe True

                if len(errors) > 3:
                    text _("...and {} more.").format(len(errors) - 3):
                        style "_default"
                        color "#fcc"
                        size gui._scale(15)
                        substitute False
                        safe True
