import type { Route } from "next";
import { redirect } from "next/navigation";

export default function OpsRedirect() {
  return <OpsRedirectView redirect={redirect} />;
}

export interface OpsRedirectViewProps {
  redirect: (href: Route) => void;
}

export function OpsRedirectView({ redirect }: OpsRedirectViewProps) {
  redirect("/insights");
  return null;
}
