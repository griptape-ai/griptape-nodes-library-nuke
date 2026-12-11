- The Nuke host API supports protocol version 2. A host that negotiates it can load more than one
  workflow and run them at the same time, naming each with `workflow_id`. A host on protocol
  version 1 keeps the old behavior: each load replaces the previous one.
