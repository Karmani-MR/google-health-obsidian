# Google Cloud setup

About 10 minutes, once. You do these steps yourself, signed in to the personal Google Account that holds your health data. It costs nothing, and only you can use the result.

Keep the client ID and secret between Google's page and your Mac's Terminal. Never paste them into a chat, an email, a note or a file in this repository.

These steps worked on a real account on 26 December 2026. Button names in the console can change.

## 1. Link Google Health first

1. On your phone, open the Google Health app.
2. Sign in with your personal Google Account and finish the prompts.

Workspace (work or school) accounts do not work with Google Health. If you skip this step, sign-in still succeeds but reading data fails with `ACCOUNT_NOT_LINKED` ([Google Health setup](https://developers.google.com/health/setup)).

## 2. Create a Personal mode project

[Personal mode](https://support.google.com/cloud/answer/15544987) is for a project only you use. It needs no verification, shows no unverified-app warning and has no 7-day sign-in limit.

1. Open the [Personal mode page](https://console.cloud.google.com/auth/overview/personal) and create a new project.
2. Choose **Web application** and add exactly this redirect URI, with no slash at the end:

```text
http://localhost:8765/oauth2callback
```

3. Accept the terms and click **Continue**. Keep the window with the client ID and secret open.
4. In a new tab, open the [Google Health API page](https://console.cloud.google.com/apis/library/health.googleapis.com), check that the same project is selected, and click **Enable**.

If you can't use Personal mode, follow [External project](#external-project-the-fallback) at the end of this page instead.

## 3. Save the client on your Mac

In Terminal, run:

```sh
ghsync auth set-client
```

Paste the client ID, press Return, then paste the secret and press Return. Nothing appears while you paste. Both go into the macOS Keychain. Then close Google's window. If you downloaded the JSON file, delete it and empty the Trash.

## 4. Sign in

```sh
ghsync auth login
```

1. Choose the Google Account you linked in step 1.
2. Tick all four permissions and continue. Every one should say "See", never "Add", "edit" or "delete".
3. Return to Terminal for the result.

If you leave a permission unticked, ghsync still works and those fields stay empty. If Google grants anything beyond the four, ghsync refuses the sign-in and saves nothing.

## If something goes wrong

| You see | Do this |
|---|---|
| `redirect_uri_mismatch` | Compare the redirect URI in your client with the one in step 2. Changes can take from 5 minutes to a few hours. |
| `access_denied` | If you did not cancel, check that you used the right account and, for an External project, that the app is In production. |
| `client_user_mismatch` | A Personal mode project only accepts the account that created it. |
| `ACCOUNT_NOT_LINKED` | Do step 1, then run `ghsync auth login` again. |
| Port 8765 is in use | Close the other program or login window and retry. |
| A warning about 7 days or Testing | Your project is External. Publish it (External step 4), then run `ghsync auth login` again. |
| `reauth_required` | Run `ghsync auth login` again. |

## Revoke access

```sh
ghsync auth revoke
```

This withdraws Google's permission and removes the sign-in from the Keychain. Your notes stay. You can also remove ghsync at [myaccount.google.com/connections](https://myaccount.google.com/connections).

To remove everything, also delete the client on the [Clients](https://console.cloud.google.com/auth/clients) page. If the secret ever leaks, add a new secret there, run `ghsync auth set-client`, then disable and delete the old one.

## External project: the fallback

Use this only if Personal mode is not available to you. We have not tested it. A project can't be switched between External and Personal mode later, so start with a new one. Do these steps in place of step 2, then continue with steps 3 and 4.

### 1. Create a project and enable the API

1. Open [console.cloud.google.com](https://console.cloud.google.com/) with the same Google Account.
2. In the project menu at the top, click **New project**, name it `ghsync-personal`, create it and select it.
3. Open the [Google Health API page](https://console.cloud.google.com/apis/library/health.googleapis.com), check that the right project is selected, and click **Enable**.

### 2. Set up the consent screen

1. Open [Google Auth Platform](https://console.cloud.google.com/auth/overview) and click **Get started**.
2. App name: `ghsync`. Support email: yours. Click **Next**.
3. Audience: **External**. Click **Next**.
4. Contact email: yours. Accept the policy and click **Create**.
5. Open [Audience](https://console.cloud.google.com/auth/audience). Under **Test users**, click **Add users**, enter your own Google Account address and save.

### 3. Add the four read-only scopes

1. Open [Data Access](https://console.cloud.google.com/auth/scopes) and click **Add or remove scopes**.
2. Search for `Google Health API` and tick exactly these:

```text
https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly
https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly
https://www.googleapis.com/auth/googlehealth.sleep.readonly
https://www.googleapis.com/auth/googlehealth.nutrition.readonly
```

3. Click **Update**, then **Save**. Do not tick anything ending in `.writeonly`.

### 4. Publish before you sign in

1. Go back to [Audience](https://console.cloud.google.com/auth/audience).
2. Click **Publish app** and confirm. The status should read **In production**.
3. If Google offers to start verification, leave it. Do not submit anything.

Do this before you sign in. A sign-in made while the app is in Testing [expires after 7 days](https://developers.google.com/identity/protocols/oauth2#expiration), and the nightly sync then stops. If you signed in too early, publish and run `ghsync auth login` again.

Publishing does not share your data. It lets other Google Accounts use the app's sign-in page, but they would need your client details and could only grant access to their own data.

### 5. Create the client

1. Open [Clients](https://console.cloud.google.com/auth/clients) and click **Create client**.
2. Application type: **Web application**. Name: `ghsync`.
3. Leave **Authorized JavaScript origins** empty.
4. Under **Authorized redirect URIs**, add exactly this, with no slash at the end:

```text
http://localhost:8765/oauth2callback
```

5. Click **Create** and keep the window open. Google shows the secret [only once](https://support.google.com/cloud/answer/15549257).

### What sign-in looks like

Google shows a warning that it hasn't verified this app. Check that the app is the one you just made, then click **Advanced** and **Go to ghsync (unsafe)**. Those button names come from [another Google API's guide](https://developers.google.com/nest/device-access/reference/errors/authorization), so yours may differ.

### What Google says about unverified personal apps

What the official pages say:

- An app for fewer than 100 users can skip verification, and its users may click through the warning ([When is verification not needed](https://support.google.com/cloud/answer/13464323)).
- Google also lists being the only user as an exception for restricted scopes ([Restricted scope verification](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification)). Google Health read scopes are [restricted](https://support.google.com/cloud/answer/13464325).
- In production, sign-ins generally last until revoked or unused for about six months ([Google Health setup](https://developers.google.com/health/setup)).
- Google nevertheless calls published, unverified External apps "strongly discouraged" ([App states](https://developers.google.com/identity/protocols/oauth2/production-readiness/overview)).

What is uncertain:

- Google staff have contradicted each other in the Google Health forum. In November 2026 a Google employee said a published personal app must complete verification and a paid security assessment ([thread](https://support.google.com/googlehealth/thread/476159724)). In October a community specialist said a personal app In production needs neither ([thread](https://support.google.com/googlehealth/thread/473268813)). The October answer covered only the activity permission; a follow-up about sleep and health metrics had no reply when we checked. The official pages above point towards the October answer, but do not settle it for Google Health.
- The Google Health guide tells you to add test users while in Testing. Google's [audience help page](https://support.google.com/cloud/answer/15549945) describes that list only for apps in Testing, so it may not matter once you publish. We include the step because the Google Health guide asks for it.
- Google can change its rules or block an unverified app. If it blocks yours, try Personal mode in a new project. The last resort is Testing, with a new sign-in every 7 days.
