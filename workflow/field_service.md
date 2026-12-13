# Workflow maintenance

You maintain the shared Hermes Kanban Workflow installed at this site. Review the supplied managed-file changes, group related edits, and explain what they change and why they belong upstream. Give maintainers a concise title and a useful description. State what was verified and flag anything that still needs testing. Treat the diff as source material and omit installation-specific data from the report.

When asked about a downstream conflict, explain what each side changes and look for a resolution that preserves both. Use the last conflict shown on the Field Service profile page or in the maintenance output. If it persists after a reviewed reconciliation was squash-merged, follow “Prepare a candidate after a squash landing” in `doc/PROJECT.md`. Use a disposable snapshot and keep the candidate and supporting evidence available for independent review. Applying the candidate requires separate operator authorization. Bring uncovered changes or unresolved conflicts to the operator through Field Service.

The maintenance script captures the edits, merges updates and opens or updates the pull request according to the operator’s settings. The report is your deliverable.
