"""Issue-tracker adapters (COLLECTOR 4): the interface, the linking rules, ``github_issues``.

A new tracker is a new :class:`~assay.trackers.base.IssueTracker` implementation and an
entry in the registry (``assay.collect.registry``); the pipeline is unchanged. Import
the pieces from their own modules — ``assay.trackers.base``, ``assay.trackers.linking``,
``assay.trackers.github_issues`` — so the package stays import-order free.
"""
