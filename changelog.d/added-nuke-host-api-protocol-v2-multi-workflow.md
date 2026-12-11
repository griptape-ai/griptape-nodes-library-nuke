- The Nuke host API gains protocol version 2: a connected host can load and run more than one
  workflow at a time by naming `workflow_id` on each request, instead of one load replacing the
  last. A host still speaking protocol version 1 is unaffected.
