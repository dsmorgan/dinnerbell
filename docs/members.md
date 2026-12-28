# Members and guests

Admins manage the household on **Admin** > **Members**. This page covers:

- **People:** [guests](#guests), [a member's preferences](#a-members-preferences), and the [controls on Members](#controls-on-members).
- **Slack:** [joining from the channel](#join-from-the-channel), and [linking Slack accounts](#link-slack-accounts).
- **The web app:** [adding a member](#add-a-member-without-slack) or [a guest](#add-a-guest-without-slack) without Slack, [signing in with a code](#sign-in-with-a-code), and [notifications](#turn-notifications-on-or-off).
- **Everything else:** [going out to eat](#go-out-to-eat), [pages left open](#pages-left-open), [Dinnerbone's weather](#dinnerbones-weather), and the [Assistant page](#the-assistant-page).

**If your household doesn't use Slack,** skip what this page says about Slack, the channel, and Dinnerbell's Home tab. The pages leave those controls out, everyone is reached through [the web app](#the-web-app), and a "message" here is a push notification.

## Guests

A guest eats with the household when a member invites them to a call. Guests answer In or Out, offer to cook, pick up, or order, and can be assigned those roles. They don't answer Maybe, join a call late or an offer, vote, suggest, coordinate, mark a meal done, or give feedback ([spec](spec.md) sections 3 and 5.5). To let a guest do those, make them a member.

Whoever invited a guest without Slack to a call, or an admin, can answer for them on the call's page. The inviter can also change the guest's dietary needs while that call's answers are open: open **Change Jo's dietary needs** beside a guest named Jo, check the needs, and select **Save needs**. The needs are the saved guest's, so they hold on every call the guest is in. Dinnerbell refuses the change while a call the guest is in is voting. A guest with Slack changes their own needs, so their inviter doesn't. An admin changes any guest's needs on **Admin** > **Members**.

## Go out to eat

Any call can end with the household going out to eat ([spec](spec.md) FR-65, [ADR 0013](adr/0013-going-out.md)).

1. While answers are open, answer **In**, then open **Nominate a place to go out** on the call. Choose a restaurant from the catalog, type a place's name, or select **Let Dinnerbell pick**. The list shows restaurants marked **Go out** first, then the rest. A new place needs its cuisine; one the catalog has doesn't. A new place has no dietary tags, so it's refused if it has to meet anyone's dietary needs. To avoid that, add it to the catalog with its tags first, with the link beside the name, then choose it.
2. Once anyone nominates, **I'll go out** appears beside **I can cook**, **I can pick up**, and **I'll order**. Turn it on if you'd go out. Nominating turns it on for you. If you're in without it, you get a message about the first place nominated. Later places show on the call, with how many would go out and how many would eat at home so far.
3. When answers close, members who are in count: with **I'll go out** on, for going out; without it, for home. Guests and anyone who joins late count toward the head count only.
   - More at home: the call goes on as usual.
   - More going out: the whole household goes out. With one place, it's decided at once. With more, you vote among the places.
   - A tie: the coordinator, or any admin, selects **Go out** or **Stay in** on the call. The call's badge on the web says **Home or out?** until then, and its card shows the count and every place nominated. If nobody does within the household's time to choose roles, 15 minutes unless an admin changed it on **Admin** > **Ranking**, or by the decision time if that comes first, the household goes out.
   - If no nominated place fits everyone who's in any more, the household eats at home. Everyone with **I'll go out** on gets a message, and the call says why.

Going out has no cook, pickup, or order roles; the coordinator owns the time, the reservation, and who drives. The decision names the coordinator, so they don't get a separate message. If nobody claimed it, Dinnerbell picks someone who's in and messages them once. History logs it as eaten out, and feedback works as for any meal.

You can also [offer to go out](#offer-to-go-out).

Keep in mind:

- **I'll go out** combines with your other offers. If you can cook and you'd go out, you count for going out, and your offer to cook still holds if the household eats at home.
- A nomination counts only while you're in. Answer Out or Maybe, and it's out of play until you answer In again. You can take back your own with **Take back**.
- If no nomination is left in play, because it was taken back, or its nominator answered Out or Maybe or was deactivated, **I'll go out** turns off for everyone. If you had it on, you get a message. Once a place is in play again, because someone nominates one or a nominator is back in, everyone who's in at home gets a message about it.
- After a tie settles into a vote, you get at least 15 minutes to vote, never past the meal time.
- A place that doesn't fit everyone who's in, because of a veto or a dietary need, is refused, as an added pick is.
- **Let Dinnerbell pick** draws only from restaurants marked **Go out**. To mark one, tick **Go out** under **How we get it** on its catalog page, or add `dine_in` to its `modes` in a [catalog file](catalog-format.md). Deciding to go out to a restaurant marks it for you. To see the marked ones, set **Way** to **Go out** on the Catalog page, or select a restaurant's **Go out** chip there.
- The Schedule page has no setting for going out. **Usual ways to get it** are ways to eat at home, and only make proposals that use them likelier. To go out, nominate a place on any call.
- A re-run keeps the nominations and counts again when answers close.
- In Slack, tap **Answer** on the call to get your card. It has **I'll go out**, **Nominate a place to go out**, and **Take back**, and so does your call on Dinnerbell's Home tab. The message about a nomination has an **I'll go out** button.
- After a tie, the coordinator's message has **Go out** and **Stay in**. An admin finds them on the Home tab, or in the call message's **⋯** menu.

### Offer to go out

If you're going out anyway, select **Make an offer** on Today, or, in Slack, on Dinnerbell's Home tab or with `/dinnerbell offer`, and set **How** to **Go out**. What happens depends on that meal's call:

- **It's taking answers:** your offer becomes a nomination. You're in, with **I'll go out** on, and the household decides. The call sets the time, so your offer's time and seats don't carry over.
- **It hasn't opened yet, and your time is after it opens:** your offer replaces that day's call, as an offer to cook does. If you call the offer off before answers would have closed, the daily call goes out after all. A call someone had scheduled stays called off, so start it again if you still want it.
- **The household is voting on where to go out:** if you're in, your offer joins the vote as a place.
- **The household is voting on a meal at home, or choosing after a tie:** your offer is refused, because the household is deciding together.
- **Anything else:** your offer stands on its own. People join until the seats are taken, and it's logged as eaten out.

## Join from the channel

If you use Slack, **Join from the channel** is on by default. Anyone in the channel who isn't in Dinnerbell can join as a guest, from **Join Dinnerbell** in Slack or by signing in on the web. Dinnerbell first checks with Slack that they're a real person in your workspace and in the channel, so bots, deactivated accounts, and people from other organizations can't join. Each admin gets a direct message for each join, with **Make member** and **Remove**. Joined guests appear in every member's **Invite a guest** list. Joining needs no extra scopes for a public channel; a private one needs `groups:read`.

To add only the people you choose, turn **Join from the channel** off. Someone who isn't linked then gets a private "I don't know your Slack account yet" message when they tap a button.

## Link Slack accounts

If you use Slack, Dinnerbell needs each member's Slack account to mention them, message them, and accept their button taps. **Admin** > **Members** shows who is linked. Dinnerbell links a member in any of these ways:

- When they sign in with Slack.
- At start and every hour, for active members whose Dinnerbell email matches their Slack email. This links only full members of your workspace, never guests or people from other organizations.
- By hand: on **Admin** > **Members**, select **Edit**, and enter their Slack member ID. In Slack, open their profile, select the three dots, then **Copy member ID**.

A link you set or clear by hand stays as you left it. To hand a member back to automatic linking, select **Back to automatic** on their edit page.

## A member's preferences

An admin can see and change any member's preferences. On **Admin** > **Members**, select **Preferences** on the member's row. You get the member's own **Preferences** page, with a banner that says whose it is, and every control on it. That includes the score their ratings make, such as "From your ratings: about −1.5", but not the ratings themselves.

- Each change saves as you make it, as on your own page. Only away days have a button.
- A change is saved as the member's, as if they had made it. The member isn't messaged, and their sign-in, sessions, and Slack link don't change.
- Each change writes an audit row with you as the actor. A member's own changes aren't audited, except dietary needs and away days.
- Setting away days answers the member Out on calls still taking answers on those days, unless they answered already.
- Dietary needs can't change while a call the member is in is voting. Change them once it's decided. If you were adding one, tell whoever's deciding the meal, because the proposals might not fit it.
- Guests have no **Preferences** page. To change a guest's dietary needs, edit their row under **Guests**. Whoever invited a guest without Slack to a call can also change them on the call's page while answers are open. Guests set their own fun mode and light, dark, or auto on their **Settings** page.
- A guest's **Settings** also has their dietary needs, last, when the household has any dietary tags. A dietary need has to be a tag of kind dietary, so a household that wants a need such as "vegetarian" adds a dietary tag for it. Tag names are unique across kinds, so merge or rename the protein tag first: vegetarian and vegan in the example catalog are protein tags, which describe dishes.

## Controls on Members

- **Remove** signs a guest out and stops them from joining again until you select **Add back**.
- **Deactivate** signs a member out everywhere and takes them out of the calls they're in that are still open, or decided with the meal still ahead: their answer turns out, their votes while voting are taken back, and any role they had is cleared, with a message to the coordinator, or each admin, to pick someone else. Offers they posted or joined, and a call whose meal time has passed, stay as they are. **Reactivate** puts none of it back; they answer again.
- Each member's row but your own has [**Sign out everywhere**](#sign-out-a-lost-device).
- While the web app is on, each active member's and guest's row also has **Sign-in code**, which makes a [code](#sign-in-with-a-code) for them.

With Slack, you also have these:

- **Add people from the channel** lists everyone in the channel who isn't in Dinnerbell, to add as a guest or a member.
- If someone joined as a guest without Slack sharing their email, signed in on the web, and you invite them by email afterward, their next **Sign in with Slack** signs them in as the member and folds the guest into it, as **Link to member** does. This works for an admin too, but never for a Slack guest account.
- If someone you invited by email joins as a guest because their Slack email differs, select **Link to member** on their guest row to move their Slack account to their membership. Anyone can take any name in Slack, so check the Slack account and email shown on the row. If that email isn't the member's, or they use a Slack guest account, you type the member's name to confirm. Admins aren't listed; an admin sets their own Slack member ID.

### Sign out a lost device

A sign-in lasts 90 days after its last use. If a member loses a phone or laptop that's signed in to Dinnerbell, or it's stolen, an admin signs them out of it:

1. On **Admin** > **Members**, find the member's row.
2. Select **Sign out everywhere**.

That ends the member's sessions on every device, whether or not the web app is on, and deletes any [sign-in code](#sign-in-with-a-code) of theirs not used yet. The member then signs in again on the devices they still have. You don't need to deactivate the member.

While the web app is on, a member can also sign out one device on their own **Preferences** > [**Devices**](#devices). Admins don't have the button on their own row: ask another admin, or, while the web app is on, sign out each device on **Devices**.

## Pages left open

**Today**, a call's page, **History**, and **Stats** keep up by themselves when they're left open, such as on a computer: about once a minute, while the tab shows, each one shows what other people changed, such as a new call or a finished one, without a reload. Coming back to the tab after 30 seconds or more catches up at once. So does a push arriving on that device, in browsers that run Dinnerbell's service worker for each push, such as Chrome, Edge, Firefox, and Android's browsers; Safari shows Dinnerbell's pushes without telling the open tab, which catches up at its next check. If you're using the page when it changes, such as with a form open, something typed, or a box you just tapped, a line at the bottom of the screen says "This page has changed." Select **Refresh** to see the change, or carry on: the page updates by itself once you're done. Either way, the parts of the page that didn't change stay as they are, with anything you typed in them. Guests' pages work the same way, and show only the calls they're invited to.

## The web app

**Admin** > **Web app** has the switch **Turn on the web app** ([ADR 0010](adr/0010-optional-web-app.md), spec [6.15](spec.md#615-web-app-and-push)). With Slack, it's off by default, and while it's off, members see no change. With no sign-in provider, it's always on, because a code is the only way to sign in.

Without Slack, the web app is how Dinnerbell reaches people ([ADR 0015](adr/0015-optional-slack.md)):

- A new household starts with it on. If you turn it off, Dinnerbell sends no notifications, and calls show only on its pages.
- Every member is on **Web app**, with nothing to choose, and whoever invites a guest can always answer for them.

While it's on:

- Members can add Dinnerbell to their phone's Home Screen. **Get the app**, linked from the sign-in page, from **Preferences**, and from **Admin** > **Web app**, shows the steps for iPhone and Android.
- With Slack, **Preferences** has **Notifications**: **Slack**, **Web app**, or **Both**. A member linked to Slack starts on **Both**. A member without a Slack link has only **Web app**, and moves to **Both** once they're linked, unless they chose otherwise while linked before.
- Slack skips direct messages, such as reminders, to members on **Web app**. Channel posts still go to the channel.
- Members can [sign in with a code](#sign-in-with-a-code), and see and sign out their [devices](#devices).
- Guests can sign in with a code you make, see only the calls they're invited to, and get [notifications about those calls](#a-guests-notifications).

A member on **Web app** who hasn't turned notifications on anywhere gets no direct messages at all.

Turning the switch off keeps each member's **Notifications** choice, every session, and every sign-in code, but hides the code pages, **Devices**, and **Sign-in code** until it's on again. It deletes every device's notifications, so each member turns them on again.

### Add a member without Slack

A member doesn't need Slack while the web app is on. They answer calls in the app and get push notifications. If your household doesn't use Slack, add every member this way.

1. On **Admin** > **Web app**, turn on the web app, if it's off.
2. On **Admin** > **Members**, add the member with any email address they use. Dinnerbell sends nothing to it.
3. Select **Sign-in code** on their row, and give them the code in person or by text. It works once, for 15 minutes.
4. On their phone, they open your Dinnerbell address, select **Get the app**, follow its steps, and [sign in with the code](#sign-in-with-a-code) in the installed app.
5. They [turn on notifications](#turn-notifications-on-or-off).

If your household uses Slack, their **Notifications** choice is **Web app**. If they join Slack later with the same email, Dinnerbell links them, and they move to **Both**.

### Add a guest without Slack

A guest without Slack can use the web app too, so they can answer and offer roles for themselves. The member who invited them, or an admin, still can too.

1. On **Admin** > **Web app**, turn on the web app, if it's off.
2. On **Admin** > **Members**, under **Guests**, add the guest, or find them if a member already invited them.
3. Select **Sign-in code** on their row, and give them the code in person or by text. It works once, for 15 minutes.
4. On their phone, they open your Dinnerbell address, select **Get the app**, follow its steps, and [sign in with the code](#sign-in-with-a-code) in the installed app.
5. On their **Settings** page, they turn on notifications.

Signed in, a guest sees only the calls they're invited to, and their **Settings** and **Stats** pages. Every other page refuses them, the Assistant included. On **Stats**, a guest sees their counts and their badges. A guest without Slack starts earning badges when they first sign in with a code, and gets the badges their counts already reach, without a post. After that, a badge post in the channel names them in plain text, and they keep earning after they sign out. They can't make their own sign-in code; when they need a new one, you make it. **Sign out everywhere** on their row signs them out of every device and deletes an unused code. **Remove** does both too. If you make a guest a member, a code you made for them as a guest stops working; make a new one.

### A guest's notifications

**A guest never sees, or gets notified about, a call they aren't invited to.** A guest gets a push only about a call they're invited to, and only for these:

- They're invited.
- A reminder to answer, as Slack sends a guest with Slack. A guest without Slack is counted in when invited, so they get none.
- A role they're given or no longer have, and a decided call called off or started over while they have a role.
- The decision, a change of place, and a change of meal time, while they're in.
- A call off, while they're in.

A guest never gets a push about a call opening, voting, a shuffle, a call that ends with everyone on their own, or an offer. If a member takes them off a call, or you remove them, they get nothing more about it, even a push already waiting. A guest has no **Notifications** choice: a guest without Slack gets pushes only, and a guest with Slack keeps getting Slack messages and also gets pushes on devices where they turn them on. The member who invited a guest without Slack keeps getting that guest's messages too, as before. A tap opens the call's page. A guest's **Settings** page lists their devices, each with **Sign out**.

### Sign in with a code

The app on your Home Screen keeps its own sign-in, apart from the browser's, and a Slack sign-in started there can finish in the browser instead. So inside the app, **Sign in with a code** is the first button on the sign-in page. A member without a Slack account signs in only this way.

First, get a code:

- **If you're signed in somewhere else**, such as with Slack on a laptop: open **Preferences**, and under **Devices**, select **Get a sign-in code**.
- **If you aren't**, or you're a guest, ask an admin. They select **Sign-in code** on your row on **Admin** > **Members**, then give you the code in person or by text.
- **If you're the first admin, or an admin who can't sign in,** run `dinnerbell admin code` with your email on the host. See [Get an admin back in](troubleshooting.md#get-an-admin-back-in).

A code is 10 characters, such as `K7M2Q-9XRTD`. It works once, for 15 minutes, and shows only once, on the page that made it. A new code replaces any code you haven't used. Deactivated members and removed guests can't get one, and a code stops working if its holder's role changes, such as a guest made a member.

On an iPhone or iPad:

1. Open **Get the app** in Safari, and follow its steps to add Dinnerbell to your Home Screen.
2. Open Dinnerbell from your Home Screen.
3. Tap **Sign in with a code**.
4. Type the code, and tap **Next**. Capitals, spaces, and the dash don't matter.
5. Check that the page says "You're signing in as" and your name, then tap **Continue**.

On Android:

1. Open **Get the app** in Chrome, and follow its steps to install Dinnerbell.
2. Open Dinnerbell from your Home screen.
3. Tap **Sign in with a code**, type the code, and tap **Next**.
4. Check your name, then tap **Continue**.

The app stays signed in for 90 days after you last use it. Signing in with a code on a device that was signed in as someone else signs that session out.

With Slack, a member who has signed in only with a code shows as **Active, not linked to Slack** on **Admin** > **Members**; before that, as **Invited**. A code never links a Slack account, so their email stays editable, and a Slack account with that verified email can still claim them by signing in with Slack. After that they show as **Active**, and their email is locked.

Changing `DINNERBELL_SECRET_KEY` ends every unused code. If more than 200 wrong codes arrive in an hour, **Admin** > **Web app** says someone may be guessing. Nobody is locked out: each address can try only 20 sign-ins a minute, too few to guess a code before it expires. Behind a proxy, everyone may share one address and its 20 tries, so after many wrong codes, wait a minute.

### Devices

**Preferences** > **Devices** lists each device you're signed in on, such as "iPhone · Safari", with when it signed in and when it was last seen. **This device** marks the one you're using.

- To sign a device out, such as a lost phone, select **Sign out** on its line. Signing out **This device** signs you out here.
- To sign yourself out everywhere, sign out each device here. An admin can sign a member out of every device with [Sign out everywhere](#sign-out-a-lost-device).

### Turn notifications on or off

If you're on **Web app** or **Both**, you get a push on each device where you turned notifications on:

- **About any call:** when it opens.
- **About a call you're in:** voting opening, a shuffle (unless you shuffled), and the decision. If you were in or maybe, also a call off, and a call that ends with everyone on their own.
- **To you:** reminders, a role you're given or lose, coordinating, a choice that's yours to make, a new place or meal time, and the other direct messages Slack would send you about a call.
- **An offer** posted for a meal, unless you made it or are away that day.
- **The [monthly recap](contributions.md#the-monthly-recap),** on the first of the month.

Badges, schedule changes, and your own offer filling up don't push. To stop reminders, turn off **Send me reminders** on **Preferences**. A tap opens the call's page, the offer's, or, for the recap, **Stats** > **Recap**. Guests get fewer, and only about calls they're invited to; see [A guest's notifications](#a-guests-notifications).

On an iPhone or iPad (iOS 16.4 or later), notifications work only in the app on the Home Screen, not in Safari:

1. Add Dinnerbell to the Home Screen, as **Get the app** shows, and open it from there.
2. Sign in in the app, such as with a code (see [Sign in with a code](#sign-in-with-a-code)).
3. Tap **Turn on** in the banner at the top of the page, or open **Preferences**, and under **Notifications**, tap **Turn on notifications**.
4. Tap **Allow**.

On Android, in Chrome or in the installed app:

1. On **Preferences**, under **Notifications**, tap **Turn on notifications**.
2. Tap **Allow**.

On a computer, in Chrome, Edge, Firefox, or Safari:

1. Select **Turn on** in the banner at the top of the page, or open **Preferences**, and under **Notifications**, select **Turn on notifications**.
2. Select **Allow**.

It then says "Notifications are on for this device." To stop them, tap or select **Turn off** there. You need **Web app** or **Both** chosen above them.

In a browser or in the app on the Home Screen, the banner shows at the top of each page while that device has no notifications, except on Admin's pages, the Assistant, and the pages with **Turn on notifications**. On an iPhone or iPad, it shows only in the app. **Turn on** turns them on right there. **Not now** hides the banner on that device for 14 days. If notifications are blocked, the banner says to allow them in the browser's site settings, or, in the app on a phone or tablet, in the device's settings, instead.

If you're on **Web app** and none of your devices has notifications on, **Today** says you won't hear about meals, on every device, until you turn them on for one device. On that device's Today, this card takes the banner's place. A guest without Slack sees the same.

Notifications go with the sign-in that turned them on. Signing out on the device, or the sign-in running out, stops them there. When you sign in again in the installed app, they turn back on by themselves, as long as the device still allows them; a browser does the same when you open any page. If someone else signs in in the app, or in the browser, on the device, it gets their notifications instead of yours. If it says notifications are blocked, allow them for Dinnerbell in the device's settings (on iPhone, **Settings** > **Notifications** > **Dinnerbell**), or, in a browser or an app installed on a computer, in its site settings for Dinnerbell, and open the page again. If it says "This browser couldn't turn on notifications," the browser refused to subscribe: it may have no push service (Brave, for example, has a setting for Google's push services), or the connection dropped. Turn that setting on if it has one, and try again; the banner stays away for 14 days after a refusal, and **Turn on notifications** on **Preferences** always tries.

Each member can have up to 10 devices; turning on an eleventh drops the one turned on longest ago. Pushes go through the device's push service, from Apple, Google, Mozilla, or Microsoft, which sees when a device gets one and how big it is, but not what it says.

## Dinnerbone's weather

In fun mode, the den on Today and on each call's page shows the season's weather. To show the weather outside instead, turn on local weather ([ADR 0011](adr/0011-local-weather.md)). It works whether or not the web app is on. With the [assistant](#the-assistant-page) on, local weather also lets members ask it about the weather today and tomorrow.

1. Open **Admin** > **Web app**, and find **Dinnerbone's weather**.
2. Select **Show local weather**.
3. Enter your **ZIP or postal code**. For a household outside the US, also change **Country** to its two-letter code, such as `CA` or `GB`.
4. Select **Save**.

The card says which place Dinnerbell found, such as "Showing the weather near Elmford, Northshire". Check that it's near you. If Dinnerbell can't find the code, or can't reach Open-Meteo, nothing is saved and the card says so: check the code and the country, or try again in a few minutes.

Within about 5 minutes, the den shows the weather there, and then updates every 1 to 3 hours. If Open-Meteo can't be reached, the card says "Couldn't reach the weather service since" and the time, and the den keeps the last weather for up to 6 hours, then shows the season's weather until Open-Meteo answers again. Nothing else in Dinnerbell waits on it.

**What leaves Dinnerbell.** When you save, Dinnerbell sends Open-Meteo the postal code and country, to find the place. After that, it sends only the place's location rounded to about 10 km. Open-Meteo also sees the server's internet address. Nothing about members is sent. While the assistant is on, it can look up the weather Dinnerbell has, so Anthropic gets the place's name and that weather when it does ([ADR 0014](adr/0014-assistant-weather.md)); never the postal code or the location. Open-Meteo's free service is for non-commercial use, and its data is licensed CC BY 4.0, which is why the pages credit it.

To turn it off, clear **Show local weather** and select **Save**. Dinnerbell stops asking at once and deletes the place and the weather it stored, the forecast included. The assistant then says local weather is off. The code stays in the field for next time; clear it too if you'd rather it didn't.

## The Assistant page

When the household's [assistant](configuration.md#the-assistant) is on, each member and admin has an **Assistant** link in the top bar. Guests and deactivated members don't, and the page answers only the member who's signed in.

1. Select **Assistant**.
2. In the message box at the bottom, ask in plain words, such as "something we haven't had in a month" or "tacos at 7, I'll cook," and select **Send**, or press Enter. Shift+Enter starts a new line.
3. When the assistant drafts something, a card shows what **Confirm** will do. Select **Confirm** to do it, or **Cancel** to drop it. Nothing changes until you confirm.
4. When the assistant does something at once, a **Done** card shows what changed. Select **Undo** to put it back.

The page works like a chat: the conversation scrolls by itself, newest at the bottom, and the message box stays in view. Select **How it works** under the heading for a summary of what happens at once, what waits for **Confirm**, and how long the conversation is kept. To start a fresh conversation, select **Clear** beside **Send**, and confirm.

### What the assistant does at once

On the Assistant page and in a direct message with Dinnerbell in Slack, these changes to your own stance happen at once, without **Confirm**:

- Your answer, a vote, a role, **I'll go out**, a suggestion, or an answer for a guest you invited.
- Your away days, unless they'd let a call's answers close early.
- **I can usually**.
- A level on **Preferences** that doesn't lift a veto, and a dietary need you add.
- Feedback that changes feedback you gave, unless it thanks the cook or leaves them a note.

**Undo** works for 30 minutes, once, and only for you. It needs no model call, so it works even while the assistant is paused at its monthly cap. If you changed the same thing since, such as your answer on the call's page, **Undo** changes nothing and says so; change it yourself there. Your first answer to a call has no **Undo**, because Dinnerbell can't un-answer you; answer again to change it. You can also ask the assistant to undo something, such as "undo that vote." If you coordinate the call and the assistant makes you a maybe, you still stop coordinating if you're a maybe when answers close, as on the call's page.

These stay drafts:

- Joining late, and an out that ends your coordinating.
- A change that brings back the only place nominated to go out to, or takes away the last one, because Dinnerbell messages people about it.
- An answer, an offer, or away days that let a call's answers close early, because Dinnerbell tells the household. So once most people have answered, most of your call actions come as drafts.
- Lifting a veto, taking off a dietary need, and a level on an item your own ratings move.
- Your first feedback on a meal, and a thank-you to the cook.
- Everything else below, and everything in a Slack channel thread.

One message does at most 5 things at once; the rest come as drafts.

### What the assistant can draft

The assistant can draft:

- **Catalog and offers:** a proposal, an offer of a catalog item, an offer to [go out](#offer-to-go-out) to a restaurant in the catalog, or new catalog items. New items open the import preview, which only adds; select **Apply** there.
- **Your part in a call:** answer, join late, vote or take back a vote, suggest a catalog item, take or give up a role, nominate a place to go out to or take back your nomination, turn **I'll go out** on or off, take back your offer, invite a guest or answer for one you invited, take a guest you invited off the call or, for a guest without Slack, change their dietary needs, take on coordinating (**I'll coordinate**), start a call, or post a call early, starting it first if there's none yet. Nominating a place, taking a nomination back, taking on coordinating, posting a call early, and anything about a guest's invitation or needs always wait for **Confirm**. Ask for several at once, such as "I'm in, put me down for pickup, and vote for the noodle place", and you get a card for each. In private, most of these happen at once (above).
- **Your own data, in private only** (this page or a direct message with Dinnerbell, never a channel thread): your levels on **Preferences**, such as "Veto mushrooms"; feedback on a meal you ate; your away days; your dietary needs, from the household's dietary tags (for a new one, add it as a dietary tag on an item in **Catalog** first); and **I can usually**. You can also ask about your own, such as "What do I veto?" Feedback replaces what you gave on that meal before, and the card says what it replaces.
- **A call you [coordinate](coordinating.md#coordinate-through-the-assistant), in private only:** start the vote now while answers are open; choose **Go out** or **Stay in** after a tie; lock a pick, break a tie, shuffle the picks, decide now, or move the decision time while voting; once it's decided, change the plan as **Adjust** does; hand off coordinating; mark the meal done once it's meal time; or call the call off, with a reason. If you started an ad-hoc call, you can call it off until it's decided. Name people as you'd say them, such as "Sam picks it up"; when a name could be two people, the assistant asks which one you mean. An admin who isn't the coordinator uses the call's page instead.
- **The catalog and meal log, anywhere, a channel thread included:** edit a catalog item, take one off the catalog or put it back; log a meal you had without a call, such as "We had Taqueria for lunch yesterday"; and edit or delete a meal you logged. An edit's card shows each change from old to new. You can change only meals you logged, even as an admin; an admin changes anyone's on **History**.

Each **Confirm** runs the same checks as the buttons on the other pages. A draft that no longer fits says why on its card, and nothing changes. A draft that edits something, such as your levels, the plan, a catalog item, or a meal, also stops if that changed elsewhere after it was drafted; ask again. A draft lasts 30 minutes, and only you can confirm it, once.

The conversation is private: other members and the admin don't see it. Dinnerbell keeps it for the household's **Conversation hours** after your last message, so follow-ups such as "something cheaper" work. At 0 hours, each message stands alone. **Clear** deletes the conversation, cancels its waiting drafts, and removes its **Done** cards; what the assistant did stays done. It asks you to confirm first. Once the household reaches its monthly cap, the page says the assistant is paused until the first of next month, or until an admin raises the cap. Links in replies aren't clickable, so a page the assistant read can't slip you a link to tap.

What the assistant sees:

- Each active member's display name, with a label such as "Member 2", so it can tell who you mean. Never a guest or a former member. A name you type, or one the assistant writes, stays in the conversation as written until **Conversation hours** delete it.
- The meal log, without who ate, and each item's household hint, such as "Well liked". It never sees anyone else's ratings or notes, nor, with Memory off, their preferences.
- Your own levels, ratings, feedback, away days, dietary needs, and **I can usually**, only when you ask in private, and with them nothing about anyone else.
- For a meal you logged, who ate, as labels, only in private.
- For a catalog edit, the item's name, kind, tags, ways, and meals; never its notes or links.
- For a call in progress, who's in, maybe, or out, and who hasn't answered yet, as labels, with the roles offered, who joined late, who coordinates, and how many are eating, guests included, as the call shows everyone. So you can ask "Who's in tonight?", in a channel thread too. Never a guest's name, the note or times on an answer, or anyone else's vote.
- For a call with places nominated to go out to, who nominated each, as labels, and how many would go out or eat at home, as the call shows everyone. A place someone typed shows only its cuisine.
- For a call you coordinate, in private, also which picks are tied, and the plan; never anyone's vote.
- When an admin has turned on [Dinnerbone's weather](#dinnerbones-weather), the local weather Dinnerbell last updated: the place's name, the weather now, today's and tomorrow's highs, lows, and chances of rain or snow, and the hours still ahead. So you can ask "Will it rain at pickup?" or "What's good on a hot day like today?" Asking never fetches new weather: Dinnerbell updates it every 1 to 3 hours, and the assistant says when what it has is over 6 hours old. It brings the weather up on its own only when it matters, such as rain at pickup time. When local weather is off, it says an admin can turn it on.

With [Memory](configuration.md#turn-on-memory) on, it also sees every active member's notes, and in private, housemates' levels, vetoes, dietary needs, and **I can usually** when you ask about their tastes. It answers taste questions from **Preferences** first, and when you tell it something **Preferences** can hold, such as a level for a place, it can set that for you instead.

[What Dinnerbell sends Anthropic](configuration.md#what-dinnerbell-sends-anthropic) has the full list.

### What the assistant remembers

With **Memory** on, Dinnerbell keeps short notes about your own tastes and habits from what you write to the assistant, here, in a direct message, or in a channel thread, such as "avoids raw fish" or "loved the noodles at the corner place". It's told to keep the food and leave out medical reasons, and to skip what you say about someone else, a rating you give a meal, or what went wrong with it; Dinnerbell also drops a note that names someone with words such as "my wife" or "the kids", but not one that uses a name or nickname. Every member's assistant reads your notes and can repeat them when asked, so it might say "Sam avoids raw fish, so not the sushi place." Only your **Notes** show them all, and only to you.

To have the assistant keep something now, ask it, such as "Remember that I like pizza on Friday nights." It saves the note at once, from your own words in that message, and says so, or tells you why it can't, such as a note about someone else. The note shows under **Notes** right away, marked "kept at your request". The assistant never pushes a note you asked for out to make room, but a later rollup may reword it when you say nearly the same again, and a note about how a meal went still expires after 180 days. The assistant is told to save a note only when you ask; Dinnerbell may still keep a note later from what you wrote. Something your Preferences can hold, such as a level on a tag, goes to Preferences instead.

To see your notes, select **Notes** beside the page's heading; it shows how many you have. The notes open over the conversation, newest first, each with **Edit** and **Remove** beside it. Without JavaScript, **Notes** opens them on a page of their own. Select **Remove** to delete a note. To correct one, select **Edit**, change its words, its kind, or, for a note about how a meal went, how long to keep it, and select **Save**. Dinnerbell checks your words as it checks the rollup's, so it refuses, and says why, a note with a link, markup, a word such as "everyone" or "recommend", or a remark about someone else such as "my wife"; leave out medical reasons too. The assistant never rewords a note you edited, and drops it only when you bring it up in a conversation. It never pushes an edited note out to make room either, so once all 20 of your notes are ones you edited or asked it to keep, it keeps no new ones until you remove some. You can also correct a note by saying so, such as "I eat dairy again"; the next rollup changes or removes it. A note must use mostly your own words, so the assistant's replies never put words in your mouth. **Clear** removes the conversation from this page at once; Dinnerbell keeps notes from it and deletes it normally within about 5 minutes. A note about how a meal went expires after 180 days; the rest stay until you remove them, an admin clears them, or you're deactivated. When an admin turns Memory off, your notes stay under **Notes**, unread, and you can still edit or remove them, until an admin deletes them.
