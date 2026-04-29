"""
One-time helper to get a Dropbox refresh token.

Run locally once. After you paste the auth code from the browser, this prints
a refresh token. Save that to your GitHub Actions secrets as
DROPBOX_REFRESH_TOKEN. You won't need to run this again.

Prereqs:
1. Create a Dropbox app at https://www.dropbox.com/developers/apps
   - Choose "Scoped access"
   - Choose "App folder" (sandboxed, recommended) or "Full Dropbox"
   - Name it something like "scotus-sync"
2. On the app's settings page, under "Permissions", enable:
   - files.content.write
   - files.content.read
   - account_info.read
   Click "Submit" at the bottom of the permissions tab.
3. Copy the App key and App secret from the Settings tab.
4. Run this script with those values:

   python dropbox_oauth.py <APP_KEY> <APP_SECRET>

5. Open the URL it prints, authorize, paste the code back.
"""

import sys

import dropbox


def main():
    if len(sys.argv) != 3:
        print("Usage: python dropbox_oauth.py <APP_KEY> <APP_SECRET>")
        sys.exit(1)

    app_key, app_secret = sys.argv[1], sys.argv[2]

    flow = dropbox.DropboxOAuth2FlowNoRedirect(
        consumer_key=app_key,
        consumer_secret=app_secret,
        token_access_type="offline",  # asks for a refresh token
    )

    auth_url = flow.start()
    print("\n1. Open this URL in your browser:")
    print(f"\n   {auth_url}\n")
    print("2. Click 'Allow'.")
    print("3. Copy the authorization code Dropbox shows you.\n")

    code = input("Paste the code here: ").strip()

    result = flow.finish(code)
    print("\nSuccess. Save these in GitHub Actions secrets:\n")
    print(f"  DROPBOX_APP_KEY        = {app_key}")
    print(f"  DROPBOX_APP_SECRET     = {app_secret}")
    print(f"  DROPBOX_REFRESH_TOKEN  = {result.refresh_token}")
    print()


if __name__ == "__main__":
    main()
