import { Link } from "react-router-dom";
import { useAuth } from "../../context/AuthContext";
import "./DeleteAccountPage.css";

/**
 * How to delete a RETINA account, in the app or on the web, and what a
 * deletion removes and keeps.
 *
 * Open to anyone: the app stores link here, and somebody who has already
 * removed the app still needs the way to do it. Every statement follows the
 * deletion itself (backend/services/accounts.py, delete_account, and
 * core/sessions.py, remove_account), the sweep of expired emailed links
 * (services/tasks/link_sweep.py) and the copies the registry mirror keeps on
 * test and staging (services/registry_mirror.py), so a change to what is
 * removed or kept is a change to this page too.
 */
export default function DeleteAccountPage() {
  // Only the app console routes this page and /account, so its own host is
  // the site the web steps happen on, on every environment.
  const host = window.location.host;
  // Where computers can be linked, one of them is unlinked rather than released.
  const { desktopLinking } = useAuth();
  return (
    <>
      <div className="page-header">
        <h1>Delete your RETINA account</h1>
        <p>
          You can delete your RETINA account yourself, in the RETINA app for iOS and Android or here on the web.
          Deleting it takes effect at once and cannot be undone.
        </p>
      </div>

      <div className="grid-2">
        <div className="card">
          <div className="card-header">
            <h3>In the RETINA app</h3>
            <span className="card-note">iOS and Android</span>
          </div>
          <div className="card-body stack">
            <ol className="deletion-text deletion-list">
              <li>Open the RETINA app and sign in, if you are not signed in already.</li>
              <li>
                Go to the <strong>Account</strong> tab.
              </li>
              <li>
                Under <strong>Delete account</strong>, type your email address to confirm.
              </li>
              <li>
                Tap <strong>Delete account</strong>, then <strong>Yes, delete my account</strong>.
              </li>
            </ol>
          </div>
        </div>

        <div className="card">
          <div className="card-header">
            <h3>On the web</h3>
            <span className="card-note">{host}</span>
          </div>
          <div className="card-body stack">
            <ol className="deletion-text deletion-list">
              <li>
                Open your <Link to="/account">Account page</Link>. If you are not signed in, enter your email address
                and we will email you a sign-in link that brings you back to it.
              </li>
              <li>
                Under <strong>Delete account</strong>, type your email address to confirm.
              </li>
              <li>
                Select <strong>Delete account</strong>, then <strong>Yes, delete my account</strong>.
              </li>
            </ol>
            <p className="deletion-text">You do not need the app to delete your account.</p>
            <div className="btn-row">
              <Link className="btn btn-primary" to="/account">
                Go to your Account page
              </Link>
            </div>
          </div>
        </div>
      </div>

      <div className="card">
        <div className="card-header">
          <h3>When you delete it</h3>
        </div>
        <div className="card-body stack">
          <ul className="deletion-text deletion-list">
            <li>Your account is deleted immediately. There is no waiting period, and it cannot be undone.</li>
            <li>You are signed out everywhere: in every browser and on every device with the app.</li>
            <li>We do not send a confirmation email.</li>
            <li>If you sign in again later with the same email address, you start a new, empty account.</li>
          </ul>
        </div>
      </div>

      <div className="grid-2">
        <div className="card">
          <div className="card-header">
            <h3>What is deleted</h3>
          </div>
          <div className="card-body stack">
            <ul className="deletion-text deletion-list">
              <li>Your account, with your email address and display name.</li>
              <li>
                Every sign-in on the account, in browsers and in the app, along with the device type and approximate
                network recorded for each.
              </li>
              <li>
                Your ownership of every node. Each node{desktopLinking && ", other than a computer you linked,"} is
                released so that anyone can claim it, just as if you had released it yourself, and the email address it
                was claimed with is cleared.
              </li>
              <li>The names you gave your nodes, including nodes you no longer own.</li>
              <li>
                Radars you added by their address are removed from the network. We stop polling them and delete their
                address, any stored password and their contact details.
              </li>
              {desktopLinking && (
                <li>
                  Computers you linked are unlinked. They stop sending, and we delete what let us recognise each
                  computer as yours.
                </li>
              )}
              <li>Your data API keys and any API access the account had.</li>
              <li>
                The push notification registrations of your devices, your notification settings and the nodes you
                muted.
              </li>
              <li>Your anomaly alert settings, the location kept for them, and the alerts sent to you.</li>
              <li>
                Sign-in links and email change links you have not used yet. They stop working. An expired link of any
                kind, including one to claim a node, is deleted within about 10 minutes of expiring, whether or not you
                delete your account.
              </li>
              <li>
                Old email addresses you changed away from. Claim links for those addresses stop working, and claim
                emails for them that have not been sent yet are cancelled.
              </li>
            </ul>
          </div>
        </div>

        <div className="card">
          <div className="card-header">
            <h3>What is kept</h3>
          </div>
          <div className="card-body stack">
            <ul className="deletion-text deletion-list">
              <li>
                {desktopLinking
                  ? "The data your nodes have recorded is kept."
                  : "Your nodes stay on the network with the data they have recorded."}{" "}
                A released node stays registered for its next owner to claim, and that owner sees only what it records
                after they claim it. A radar you added{desktopLinking && " or a computer you linked"} stays on record as
                retired.
              </li>
              <li>
                Contact details entered on a node itself during its setup belong to the node, not to your account. They
                stay with the node until it is set up again or retired.
              </li>
              <li>
                If a node asked you by email to claim it, that request belongs to the node, so it keeps the address it
                was given, even one you have changed away from. A link for the address you have now keeps working until
                it expires, and opening it after you delete your account creates a new, separate account.
              </li>
              <li>
                If you allowed one of your nodes to register again, or cancelled that, the node&rsquo;s record of it
                keeps only the account&rsquo;s internal ID.
              </li>
              <li>
                Some records keep the account&rsquo;s internal ID. A node&rsquo;s history records which account renamed
                it or switched its location between public and private, each radar you added records that you added it
                and that you removed it,
                {desktopLinking && " each computer you linked records that you linked it and that you unlinked it,"} and a
                node records which account it last sent an offline alert to.
              </li>
              <li>
                The administrators&rsquo; event log names the account by its internal ID. It notes that the account
                was deleted, which nodes it released, actions administrators took on it, and that you allowed one of
                your nodes to register again or cancelled that. Older entries about data API access or about letting a
                node register again may still name your email address. The log keeps only a set number of recent
                entries, so each of these is eventually replaced.
              </li>
              <li>
                A record of each email we sent you (the address, the subject and whether it was delivered, but not the
                message itself) is deleted 7 days after it was sent.
              </li>
              <li>
                Our test and staging servers keep a copy of accounts that have signed in or own a node. Deleting your
                account removes the sign-ins and node ownership copied there at the next sync, but not yet that copy of
                the account with its email address.
              </li>
              <li>
                Daily backups of the account database are kept for 30 days, so your account can remain in them for up
                to 30 days after you delete it.
              </li>
            </ul>
          </div>
        </div>
      </div>
    </>
  );
}
