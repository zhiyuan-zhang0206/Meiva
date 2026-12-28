"""POST once as the root does and write the status: the proxy variables are those of a process."""

import sys

from meiva_meta_harness.host_deploy.node_deploy import default_http_post

if __name__ == "__main__":
    _ = sys.stdout.write(str(default_http_post(sys.argv[1], {}, "host-token", 5.0)[0]))
