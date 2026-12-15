# Google sign-in and Google Calendar: OAuth setup

Syncmily uses one Google Cloud project and one OAuth web client for two flows:

| Flow | Starts at | Callback to register | Scopes |
|---|---|---|---|
| Continue with Google | `/accounts/google/login/` | `https://syncmily.app/accounts/google/callback/` | `openid`, `userinfo.email` |
| Connect Google Calendar | `/calendars/google/connect/<id>/` | `https://syncmily.app/calendars/google/callback/` | the two above and `calendar.events.readonly` |

## "Error 403: access_denied" / "has not completed the Google verification process"

The OAuth app's publishing status is **Testing**, and the person isn't on its
test user list. Google shows this on its own page and never calls Syncmily back,
so no code change can remove it. Publish the app (below).

- Google exempts requests for only name, email and profile from the test user
  list, unless the app also requests other scopes. To see which flow was blocked,
  open the error details on Google's page and read `scope` or `redirect_uri`.
- In Testing, Google also ends calendar access 7 days after consent, so testers
  have to reconnect Google Calendar every week.

Other errors on Google's page:

| Error | Cause |
|---|---|
| `redirect_uri_mismatch` | The callback isn't registered on the client exactly as sent, including `https` and the final `/` |
| `invalid_client` | `GOOGLE_CLIENT_ID` is wrong, or the client was deleted |
| `org_internal` | The audience is Internal instead of External |

A wrong `GOOGLE_CLIENT_SECRET` fails after Google's page: Syncmily shows "Google
couldn't sign you in", and the log has `event=google_sign_in_failed` with
`outcome=exchange_failed`.

## 1. Before publishing

1. Deploy a release that serves `https://syncmily.app/about/` and
   `https://syncmily.app/privacy/`, and read the privacy policy. It must be true.
2. Set these Elastic Beanstalk environment properties:
   - `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` from the same web client
   - `GOOGLE_REDIRECT_URI` = `https://syncmily.app/calendars/google/callback/`
     (used by the calendar flow only; sign-in builds its own from the host)
   - `DJANGO_SUPPORT_EMAIL` = an address the team reads
3. In [Search Console](https://search.google.com/search-console), verify
   `syncmily.app` as a Domain property (a DNS TXT record), signed in as an Owner
   or Editor of the Google Cloud project.

## 2. Configure the Google Auth Platform

Open <https://console.cloud.google.com/auth/overview> and pick the project that
owns the production client: its number is the digits before the first `-` in
`GOOGLE_CLIENT_ID`. Names in the console change now and then.

1. **Branding**
   - App name: `Syncmily`, and a support email
   - Application home page: `https://syncmily.app/about/`. Don't use
     `https://syncmily.app/`: it opens the sign-in page, which Google rejects.
   - Privacy policy: `https://syncmily.app/privacy/`
   - Authorized domains: `syncmily.app`
   - Developer contact email
2. **Clients** → the production web client
   - Authorized redirect URIs: the two callbacks in the table above
   - Authorized JavaScript origins: none needed
   - Keep a separate client, ideally in a separate project, for localhost.
3. **Data Access** → Add or remove scopes: `openid`,
   `.../auth/userinfo.email` and `.../auth/calendar.events.readonly`. Remove
   anything else, including the older `calendar.readonly` and `userinfo.profile`.
   The console shows which are sensitive.

## 3. Publish

**Audience** → user type **External** → Publishing status → **Publish app** →
confirm. The status changes to **In production**, and nobody needs to be on the
test user list any more. Anyone who connected a calendar in Testing should
reconnect it once.

Until verification finishes:

- Continue with Google works for any Google account. Google may leave out the app
  name and logo.
- Connect Google Calendar shows "Google hasn't verified this app", and at most 100
  new people can accept it over the project's lifetime. The cap can't be reset.

Some Google Workspace and supervised accounts stay blocked by their
administrator. Those people can use a username and password.

## 4. Verify

1. Verify and publish the branding from the **Branding** page.
2. In the **Verification Center**, request data access verification for
   `calendar.events.readonly`. Google asks for:
   - **A justification.** For example: "Syncmily shows a parent's Google Calendar
     events in the family's shared schedule and warns about overlapping plans. It
     calls only events.list on the primary calendar and never writes. Free/busy
     scopes aren't enough because the schedule shows each event's title and place."
   - **A demo video** (unlisted on YouTube), in English: the consent screen with
     the app name, the address bar showing the client ID, granting access, then
     imported events in the schedule, and disconnecting.
3. Answer Google's emails to the developer contact. Google's pages give from 10
   days to several months for a review.

Adding a scope later means updating the privacy policy and verifying again.

## Check it

Locally, use a client with `http://localhost:8000/accounts/google/callback/` and
`http://localhost:8000/calendars/google/callback/` registered, put its values in
`.env`, and leave `GOOGLE_REDIRECT_URI` empty.

```
python manage.py test accounts.tests.test_signup calendars syncmily.tests.test_public_pages
```

In production, with a Google account that was **never** a test user:

1. `/about/` and `/privacy/` open in a private window without signing in.
2. Continue with Google ends on the dashboard.
3. Start again and press Cancel or Back on Google's page. The sign-in page says
   what to do instead.
4. Connect Google Calendar imports events. Expect the unverified app warning until
   step 4 above is done.
5. Username sign-in, sign-up, password reset and sign-out still work.

## References

- [Publishing status and test users](https://support.google.com/cloud/answer/15549945)
- [Verification requirements](https://support.google.com/cloud/answer/13464321)
- [Home page requirements](https://support.google.com/cloud/answer/13807376)
- [Privacy policy requirements](https://support.google.com/cloud/answer/13806988)
