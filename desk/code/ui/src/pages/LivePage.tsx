import { AccountDashboard } from "../components/AccountDashboard";

export function LivePage(): JSX.Element {
  return <AccountDashboard accountTypeFilter="live" mode="live" />;
}
