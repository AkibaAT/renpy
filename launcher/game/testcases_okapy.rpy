init python:

    def check_api_registry():
        """
        Checks that loading projects keep their API port.
        """

        import socket
        import subprocess
        import sys

        path = "/okapy-test"

        with socket.socket() as sock:
            sock.bind(("localhost", 0))
            port = sock.getsockname()[1]
            process = subprocess.Popen([ sys.executable, "-c", "input()" ], stdin=subprocess.PIPE)

            try:
                project.register_api_server(path, port, process)

                if project.get_project_api_port(path) is not None:
                    return False

                sock.listen()

                if project.get_project_api_port(path) != port:
                    return False
            finally:
                process.communicate(b"\n")

        return project.get_project_api_port(path) is None and not project._active_api_servers


testsuite okapy:
    setup:
        python:
            import shutil
            import tempfile

            okapy_old_projects = persistent.projects_directory
            okapy_projects = tempfile.mkdtemp(prefix="renpy-test-")

            for i in ("My VN [demo]", "Curly {b}name{x}", "Plain"):
                os.makedirs(os.path.join(okapy_projects, i, "game"))

            persistent.projects_directory = okapy_projects

    teardown:
        python:
            persistent.projects_directory = okapy_old_projects
            shutil.rmtree(okapy_projects)

    testcase project_names:
        click "refresh"
        click "Plain"
        click "demo"
        assert eval project.current.name == "My VN [demo]"
        click "Curly"
        assert eval project.current.name == "Curly {b}name{x}"

    testcase api_port:
        python:
            import socket

            okapy_socket = socket.create_server(("localhost", 0))
            okapy_path = project.manager.get("My VN [demo]").path
            project.register_api_server(okapy_path, okapy_socket.getsockname()[1], None)

        click "refresh"
        pause until "demo] (API:"

        python:
            okapy_socket.close()
            project.unregister_api_server(okapy_path)

    testcase api_registry:
        assert eval check_api_registry()
