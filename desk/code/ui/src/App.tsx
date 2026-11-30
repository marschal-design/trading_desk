import { Routes, Route, Navigate } from "react-router-dom";
import { Toasts } from "./components/Toasts";
import { AppShell } from "./layout/AppShell";
import { AnalyticsPage } from "./pages/AnalyticsPage";
import { CalendarPage } from "./pages/CalendarPage";
import { DemoPage } from "./pages/DemoPage";
import { HomePage } from "./pages/HomePage";
import { LivePage } from "./pages/LivePage";
import { ManagementPage } from "./pages/ManagementPage";
import { StrategyManagerPage } from "./pages/StrategyManagerPage";
import { useBusSubscriptions } from "./store/busStore";
import { TooltipProvider } from "./ui/Tooltip";

export default function App(): JSX.Element {
  // Wire up bus event ingestion + default subscriptions
  useBusSubscriptions();

  return (
    <TooltipProvider>
      <Routes>
        <Route element={<AppShell />}>
          <Route path="/" element={<Navigate to="/home" replace />} />
          <Route path="/home" element={<HomePage />} />
          <Route path="/management" element={<ManagementPage />} />
          <Route path="/strategy-manager" element={<StrategyManagerPage />} />
          <Route path="/analytics" element={<AnalyticsPage />} />
          <Route path="/calendar" element={<CalendarPage />} />
          <Route path="/demo" element={<DemoPage />} />
          <Route path="/live" element={<LivePage />} />
          <Route path="*" element={<Navigate to="/home" replace />} />
        </Route>
      </Routes>
      <Toasts />
    </TooltipProvider>
  );
}
