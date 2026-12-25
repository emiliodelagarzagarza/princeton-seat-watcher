// "Copy seat token" bookmarklet: copies the registrar site's current public API token to your clipboard.
//
// 1. Make a new bookmark called "Copy seat token" and paste the ONE-LINE version below as its URL.
// 2. Open or RELOAD https://registrar.princeton.edu/course-offerings (a tab left open overnight holds an old token).
// 3. Click the bookmark. A running watcher notices the clipboard within about 5 seconds.
//    If the browser refuses the clipboard write, a dialog shows the token preselected: press Cmd+C.
//
// The token is read from the page itself. Do not switch this to the site's /course-offerings/token route:
// Cloudflare answers that one with 403, even in a normal browser.
//
// One-line version (copy everything on the next line):
javascript:(async()=>{const t=((window.drupalSettings||{}).ps_registrar||{}).apiToken;if(!t){alert('No token on this page. Open registrar.princeton.edu/course-offerings first, then click this again.');return;}try{await navigator.clipboard.writeText(t);alert('Seat token copied. The watcher picks it up within seconds.');}catch(_){prompt('Press Cmd+C to copy this token:',t);}})();

// Without the bookmarklet: View Page Source on that page, search for  apiToken , copy the quoted string after it,
// then run:  python3 watcher.py --set-token
