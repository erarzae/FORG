import Image from "next/image";

export function SignInScreen({ failed }: { failed: boolean }) {
  return (
    <main className="sign-in">
      <section className="sign-in-panel" aria-labelledby="sign-in-title">
        <h1 className="brand" id="sign-in-title">
          <span className="brand-mark" aria-hidden="true">
            <Image src="/forg-logo.webp" alt="" fill sizes="20px" style={{ objectFit: "contain" }} />
          </span>
          FORG
        </h1>
        <p>Sign in with GitHub to open your workspace. If you are new, this creates your account.</p>
        {failed && (
          <p className="task-feedback failure" role="alert">Sign-in did not finish. Try again.</p>
        )}
        {/* A plain link: Next.js could prefetch its own and start sign-in early. */}
        <a className="sign-in-action" href="/sign-in">
          <span aria-hidden="true">&gt;</span> Continue with GitHub
        </a>
      </section>
    </main>
  );
}
