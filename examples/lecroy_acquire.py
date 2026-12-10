import os

from lab_scopes.lecroy import LeCroyScope


# Set LECROY_SCOPE_IP to the scope's address before running.
with LeCroyScope(os.environ["LECROY_SCOPE_IP"], verbose=True) as scope:
    data, header = scope.acquire("C1")
    print(scope.idn_string)
    print(len(data), len(header))
