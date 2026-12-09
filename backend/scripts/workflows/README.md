# Workflow Scripts

This folder is the permitted home for `script_ref` workflows.

Rules for the MVP:

- only place deliberately approved scripts here
- Python scripts preferred
- no free-form shell commands from workflow definitions
- inputs come via fixed `args` or `WORKFLOW_INPUT`

This keeps `script_ref` controllable and cleanly separates workflow scripts from admin/setup scripts.
