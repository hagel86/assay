"""What the hostile-agent Docker tests run in their containers, and the stage they run on.

Item 6 of the testing-methods brief. ``provider``, ``collector`` and ``agent`` are scripts:
each is run, as it is written here, in a container of the test's own (``stage.source`` reads
it). ``stage`` makes those containers and wires them to each trial's gateway. The tests are
``tests/test_eval_hostile_agent_docker.py``.
"""
