# Preserve the site path in Workbench previews

The previous HTML viewer put the entry name in a query string. Relative URLs
then resolved against a media endpoint, and the opaque frame could not rely on
a same-site browser session for its subresources. Rewriting references in HTML
would still miss URLs in stylesheets, imported modules and runtime requests.

We kept the opaque frame and gave it a short-lived read URL with a real path.
The browser gateway owns the credential and response policy. Only the Agent's
Host knows the filesystem, so it checks the boundary on each open, including
reads relayed from another Host. The ordinary media endpoint stays passive.

Workspace reports often link to sibling directories. A workspace entry therefore
shares the workspace with its scripts. An outside entry shares only its containing
directory, since its siblings at the next level can include private host files.
The Workbench owns navigation between files so an HTML site uses the same tabs,
file viewers and browser history as a Markdown report.

A directory alias can have a different spelling from the real file path, and its
destination can change after a page opens. The owner resolves the workspace or
outside parent once when issuing the grant. The gateway keeps that canonical
directory for subsequent reads. This lets aliases work without letting a later
symlink change move an existing grant to another directory.
