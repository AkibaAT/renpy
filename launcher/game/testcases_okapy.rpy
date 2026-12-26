init python:

    def check_extension_labels():
        """
        Checks the addresses the VS Code extension labels install from.
        """

        urls = [ ]
        old_manifest = installer.manifest
        installer.manifest = lambda url, **kwargs: urls.append(url)

        try:
            for label in ("reinstall_vscode", "upgrade_vscode_extension"):
                # The first node of each label is its python block.
                renpy.game.script.lookup(label).next.execute()
        finally:
            installer.manifest = old_manifest

        base = editor.EXTENSIONS_URL + "/vscode/"
        return urls == [ base + "vscode.py", base + "upgrade_extension.py" ]

    def check_dlc_url(base_name, expected, branch="release"):
        """
        Checks the DLC address used when `base_name` is installed.
        """

        from renpy import vc_version

        urls = [ ]
        old = updater.update, updater.get_installed_state, vc_version.branch
        vc_version.branch = branch
        updater.update = lambda url, **kwargs: urls.append(url)
        updater.get_installed_state = lambda: { "sdk" : { "base_name" : base_name } }

        try:
            add_dlc("steam")
        finally:
            updater.update, updater.get_installed_state, vc_version.branch = old

        return urls == [ expected ]


testsuite okapy:
    testcase extension_labels:
        assert eval check_extension_labels()

    testcase dlc_urls:
        assert eval check_dlc_url("renpy-8.6.3", "{}/{}/updates.json".format(UPDATE_BASE_URL, ".".join(str(i) for i in version_tuple[:-1])))
        assert eval check_dlc_url("renpy-8.7.0.26122401+nightly", NIGHTLY_BASE_URL + "/updates.json")
        assert eval check_dlc_url("renpy-8.6.3", PRERELEASE_BASE_URL + "/updates.json", "fix")
