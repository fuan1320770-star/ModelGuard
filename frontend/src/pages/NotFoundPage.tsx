import { Link } from "react-router-dom";
import { Compass } from "lucide-react";
import { PageHeader } from "../components/Layout";
import { EmptyState } from "../components/EmptyState";

export function NotFoundPage() {
  return (
    <div className="page">
      <PageHeader title="Not found" description="That page does not exist in this workspace." />
      <div className="card">
        <EmptyState
          icon={Compass}
          title="404 — off the observable path"
          action={
            <Link className="btn btn-primary" to="/">
              Back to overview
            </Link>
          }
        >
          Check the URL or return to the control surface.
        </EmptyState>
      </div>
    </div>
  );
}