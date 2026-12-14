# Threat Model

Repository files, PR descriptions, retrieved documents, and test names are untrusted data. Prompt-injection text is not executed or treated as instructions. The current local engine has no deployment, shell, secret, or repository mutation capability from model output. Evidence is tied to a source location and Git revision. A live provider integration must use least privilege, bounded input, timeouts, retry limits, secret isolation, and strict evidence-reference validation before activation.
