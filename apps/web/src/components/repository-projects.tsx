import type { DetectedProject, RepositoryProfile } from "@/lib/api/client";

const dependencyLabels: Record<DetectedProject["dependencies"], string> = {
  none: "No packages needed",
  present: "Packages are in the repository",
  missing: "Packages are missing, so FORG needs a dependency strategy to test or build it",
  unknown: "The list of packages cannot be read",
};

/** What FORG found out about how a repository is built. */
export function RepositoryProjects({ profile }: { profile: RepositoryProfile }) {
  return (
    <>
      <h4>Detected projects</h4>
      {profile.projects.length === 0 && profile.not_executable.length === 0 && (
        <p>No supported project was recognised.</p>
      )}
      <ul>
        {profile.projects.map((project) => (
          <li key={`${project.ecosystem}-${project.root}`}>
            <code>{project.root === "." ? "Whole repository" : project.root}</code>:{" "}
            {[...project.languages, ...project.frameworks, ...project.build_systems].join(", ") ||
              project.ecosystem}
            {project.package_manager && ` with ${project.package_manager}`}
            <small>{dependencyLabels[project.dependencies]}</small>
            {project.problems.map((problem) => <small key={problem}>{problem}</small>)}
          </li>
        ))}
        {profile.not_executable.map((name) => (
          <li key={name}>{name}: recognised, but FORG cannot run it yet</li>
        ))}
      </ul>
    </>
  );
}
