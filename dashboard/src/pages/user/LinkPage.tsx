import { Navigate, useNavigate, useParams } from "react-router-dom";

import { useAuth } from "../../context/AuthContext";
import CodeForm from "./link/CodeForm";
import { InTheWay, Linked, Refused, Unavailable } from "./link/LinkOutcome";
import LinkQuestion from "./link/LinkQuestion";
import { linkCode } from "./link/linkOptions";
import { useLinking } from "./link/useLinking";
import "./link/link.css";

const WRONG_CODE = "This code is wrong or has run out. Compare it with your computer’s screen, or get a new one there.";

/** Linking the computer that shows a code to the signed-in account. The code
 *  is in the address, so a reload and a sign-in on the way both keep it. */
export default function LinkPage() {
  const { user, desktopLinking } = useAuth();
  const { code: typed } = useParams();
  const navigate = useNavigate();
  const code = linkCode(typed ?? "");

  return (
    <>
      <div className="page-header">
        <h1>Link a computer</h1>
        <p>Connect a computer that runs the RETINA Node app to your account.</p>
      </div>
      <div className="card desklink-card">
        <div className="card-body">
          {!desktopLinking ? (
            <Unavailable />
          ) : !code ? (
            <CodeForm key={typed ?? ""} initial={typed} onCode={(next) => navigate(`/link/${next}`)} />
          ) : code !== typed ? (
            <Navigate to={`/link/${code}`} replace />
          ) : (
            // Another code or another account starts from nothing.
            <Linking key={`${user?.id} ${code}`} code={code} email={user?.email} />
          )}
        </div>
      </div>
    </>
  );
}

function Linking({ code, email }: { code: string; email: string }) {
  const navigate = useNavigate();
  const { stage, busy, answer, again, lapse } = useLinking(code);

  switch (stage.at) {
    case "reading":
      return (
        <p className="desklink-text" role="status">
          Checking the code…
        </p>
      );
    case "asking":
      return (
        <LinkQuestion
          request={stage.request}
          gone={stage.gone}
          email={email}
          busy={busy}
          onAnswer={(option) => answer(stage.request, option)}
          onLapse={lapse}
        />
      );
    case "linked":
      return <Linked option={stage.option} email={email} />;
    case "refused":
      return <Refused />;
    case "trouble":
      return stage.trouble.kind === "not_found" ? (
        <CodeForm
          initial={code}
          refusal={WRONG_CODE}
          // The same code leaves the address as it is, so it is asked for here.
          onCode={(next) => (next === code ? again() : navigate(`/link/${next}`, { replace: true }))}
        />
      ) : (
        <InTheWay trouble={stage.trouble} busy={busy} onAgain={again} />
      );
  }
}
