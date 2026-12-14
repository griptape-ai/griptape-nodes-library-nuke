- The Nuke host API supports protocol version 2. A host that negotiates it can load more than one
  workflow and run them at the same time, naming each with `workflow_id`. Version 2 needs an
  engine that tells listeners which workflow each event belongs to; on an older engine the library
  offers version 1 only. A host on version 1 keeps the old behavior: each load replaces the
  previous one.
