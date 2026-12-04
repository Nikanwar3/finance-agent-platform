"use client";
import React, { useEffect, useMemo, useState } from "react";
import axios from "axios";
import Link from "next/link";
import { ArrowLeft, CheckCircle2, Clock3, TimerReset, XCircle } from "lucide-react";
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
  Bar,
  BarChart,
} from "recharts";

const API_BASE = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000/api";

// Fixed status roles — never reassigned/cycled, and always paired with an
// icon + label (never color alone) wherever they appear below.
const STATUS_COLOR = {
  succeeded: "#10b981", // emerald — matches the "completed" checkmark on the portfolio page
  failed: "#f43f5e", // rose — the one new "critical" role this dashboard introduces
  other: "#64748b", // slate — running/pending/retrying folded together for the volume chart
};

type WorkflowStatsBucket = {
  date: string;
  succeeded: number;
  failed: number;
  running: number;
  pending: number;
  retrying: number;
  total: number;
};

type WorkflowStatsResponse = {
  workflow_type: string | null;
  buckets: WorkflowStatsBucket[];
  totals: WorkflowStatsBucket;
};

type ProcessingTimeReport = {
  workflow_type: string;
  sample_size: number;
  avg_automated_minutes: number | null;
  manual_baseline_minutes: number;
  minutes_saved_per_run: number | null;
  percent_faster: number | null;
};

function StatTile({
  label,
  value,
  sublabel,
  icon,
  accent,
}: {
  label: string;
  value: string;
  sublabel?: string;
  icon: React.ReactNode;
  accent: string;
}) {
  return (
    <div className="bg-gray-800/80 backdrop-blur-sm rounded-xl p-5 border border-gray-700/50 flex flex-col gap-3">
      <div className="flex items-center justify-between">
        <span className="text-[10px] font-bold text-gray-400 uppercase tracking-wider">{label}</span>
        <div style={{ color: accent }}>{icon}</div>
      </div>
      <div className="text-2xl font-black tracking-tight text-gray-100">{value}</div>
      {sublabel && <div className="text-xs text-gray-500">{sublabel}</div>}
    </div>
  );
}

export default function AnalyticsDashboard() {
  const [stats, setStats] = useState<WorkflowStatsResponse | null>(null);
  const [processingTime, setProcessingTime] = useState<ProcessingTimeReport | null>(null);
  const [days, setDays] = useState(30);
  const [showTable, setShowTable] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;

    const fetchData = async () => {
      try {
        const [{ data: statsData }, { data: timeData }] = await Promise.all([
          axios.get<WorkflowStatsResponse>(`${API_BASE}/analytics/workflow-stats`, {
            params: { workflow_type: "month_end_close", days },
          }),
          axios.get<ProcessingTimeReport>(`${API_BASE}/metrics/processing-time`, {
            params: { workflow_type: "month_end_close" },
          }),
        ]);
        if (!cancelled) {
          setStats(statsData);
          setProcessingTime(timeData);
          setError(null);
        }
      } catch (e) {
        if (!cancelled) setError("Could not reach the analytics API.");
        console.error(e);
      }
    };

    fetchData();
    const interval = setInterval(fetchData, 15000);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, [days]);

  const chartData = useMemo(() => {
    if (!stats) return [];
    return stats.buckets.map((b) => ({
      ...b,
      completionRate: b.total > 0 ? Math.round((b.succeeded / b.total) * 1000) / 10 : 0,
      failureRate: b.total > 0 ? Math.round((b.failed / b.total) * 1000) / 10 : 0,
      other: b.running + b.pending + b.retrying,
    }));
  }, [stats]);

  const totals = stats?.totals;
  const completionRatePct =
    totals && totals.total > 0 ? Math.round((totals.succeeded / totals.total) * 1000) / 10 : null;
  const failureRatePct = totals && totals.total > 0 ? Math.round((totals.failed / totals.total) * 1000) / 10 : null;

  return (
    <div className="min-h-screen bg-gray-900 text-white p-6 lg:p-8 font-sans selection:bg-blue-500/30">
      <header className="mb-8 flex flex-col md:flex-row justify-between items-start md:items-center gap-4">
        <div>
          <Link
            href="/"
            className="inline-flex items-center gap-1.5 text-xs text-gray-400 hover:text-gray-200 transition-colors mb-3"
          >
            <ArrowLeft className="w-3.5 h-3.5" /> Portfolio Overview
          </Link>
          <h1 className="text-3xl font-extrabold bg-clip-text text-transparent bg-gradient-to-r from-blue-400 to-indigo-400 mb-2 drop-shadow-[0_0_15px_rgba(96,165,250,0.3)]">
            Workflow Analytics
          </h1>
          <h2 className="text-gray-400 text-sm font-medium tracking-wide uppercase">
            Close Completion &amp; Failure Rates
          </h2>
        </div>

        <div className="flex items-center gap-2 bg-gray-800/80 border border-gray-700/50 rounded-lg p-1">
          {[7, 30, 90].map((d) => (
            <button
              key={d}
              onClick={() => setDays(d)}
              className={`px-3 py-1.5 text-xs font-bold rounded-md transition-colors ${
                days === d ? "bg-indigo-600 text-white" : "text-gray-400 hover:text-gray-200"
              }`}
            >
              {d}d
            </button>
          ))}
        </div>
      </header>

      {error && (
        <div className="mb-6 rounded-lg border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-300">
          {error}
        </div>
      )}

      <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-4 lg:gap-6 mb-6 lg:mb-8">
        <StatTile
          label="Total Runs"
          value={totals ? String(totals.total) : "—"}
          sublabel={`last ${days} days`}
          icon={<Clock3 className="w-5 h-5" />}
          accent="#818cf8"
        />
        <StatTile
          label="Completion Rate"
          value={completionRatePct !== null ? `${completionRatePct}%` : "—"}
          sublabel={totals ? `${totals.succeeded} succeeded` : undefined}
          icon={<CheckCircle2 className="w-5 h-5" />}
          accent={STATUS_COLOR.succeeded}
        />
        <StatTile
          label="Failure Rate"
          value={failureRatePct !== null ? `${failureRatePct}%` : "—"}
          sublabel={totals ? `${totals.failed} failed` : undefined}
          icon={<XCircle className="w-5 h-5" />}
          accent={STATUS_COLOR.failed}
        />
        <StatTile
          label="Time Saved / Run"
          value={
            processingTime?.minutes_saved_per_run != null
              ? `${Math.round(processingTime.minutes_saved_per_run)}m`
              : "—"
          }
          sublabel={
            processingTime?.percent_faster != null
              ? `${Math.round(processingTime.percent_faster)}% faster than manual`
              : `baseline: ${processingTime?.manual_baseline_minutes ?? "—"}m/run`
          }
          icon={<TimerReset className="w-5 h-5" />}
          accent="#818cf8"
        />
      </div>

      <div className="grid grid-cols-1 xl:grid-cols-2 gap-6 lg:gap-8 mb-6 lg:mb-8">
        <div className="bg-gray-800/80 backdrop-blur-sm rounded-xl p-6 border border-gray-700/50">
          <h3 className="text-lg font-bold mb-1 text-gray-100 flex items-center gap-2">
            <div className="w-1.5 h-5 bg-indigo-500 rounded-full shadow-[0_0_10px_rgba(79,70,229,0.8)]" />
            Completion / Failure Rate
          </h3>
          <p className="text-xs text-gray-500 mb-4">Percent of runs started each day, by outcome</p>
          <div className="h-64 w-full">
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={chartData} margin={{ top: 10, right: 10, left: -10, bottom: 0 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="#374151" vertical={false} />
                <XAxis dataKey="date" stroke="#6b7280" fontSize={11} tickLine={false} axisLine={false} />
                <YAxis
                  stroke="#6b7280"
                  fontSize={11}
                  tickLine={false}
                  axisLine={false}
                  domain={[0, 100]}
                  tickFormatter={(v) => `${v}%`}
                />
                <Tooltip
                  cursor={{ stroke: "#4b5563", strokeWidth: 1 }}
                  contentStyle={{
                    backgroundColor: "rgba(17,24,39,0.9)",
                    border: "1px solid rgba(75,85,99,0.8)",
                    borderRadius: "12px",
                  }}
                  labelStyle={{ color: "#e5e7eb", fontWeight: "bold" }}
                  formatter={(value, name) => [`${value}%`, name]}
                />
                <Legend wrapperStyle={{ fontSize: 12 }} />
                <Line
                  type="monotone"
                  dataKey="completionRate"
                  name="Completed"
                  stroke={STATUS_COLOR.succeeded}
                  strokeWidth={2}
                  dot={{ r: 3 }}
                  activeDot={{ r: 5 }}
                />
                <Line
                  type="monotone"
                  dataKey="failureRate"
                  name="Failed"
                  stroke={STATUS_COLOR.failed}
                  strokeWidth={2}
                  dot={{ r: 3 }}
                  activeDot={{ r: 5 }}
                />
              </LineChart>
            </ResponsiveContainer>
          </div>
        </div>

        <div className="bg-gray-800/80 backdrop-blur-sm rounded-xl p-6 border border-gray-700/50">
          <h3 className="text-lg font-bold mb-1 text-gray-100 flex items-center gap-2">
            <div className="w-1.5 h-5 bg-indigo-500 rounded-full shadow-[0_0_10px_rgba(79,70,229,0.8)]" />
            Run Volume
          </h3>
          <p className="text-xs text-gray-500 mb-4">Workflow runs started each day, by outcome</p>
          <div className="h-64 w-full">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={chartData} margin={{ top: 10, right: 10, left: -10, bottom: 0 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="#374151" vertical={false} />
                <XAxis dataKey="date" stroke="#6b7280" fontSize={11} tickLine={false} axisLine={false} />
                <YAxis stroke="#6b7280" fontSize={11} tickLine={false} axisLine={false} allowDecimals={false} />
                <Tooltip
                  cursor={{ fill: "rgba(79,70,229,0.08)" }}
                  contentStyle={{
                    backgroundColor: "rgba(17,24,39,0.9)",
                    border: "1px solid rgba(75,85,99,0.8)",
                    borderRadius: "12px",
                  }}
                  labelStyle={{ color: "#e5e7eb", fontWeight: "bold" }}
                />
                <Legend wrapperStyle={{ fontSize: 12 }} />
                <Bar dataKey="succeeded" name="Succeeded" stackId="runs" fill={STATUS_COLOR.succeeded} radius={[0, 0, 0, 0]} />
                <Bar dataKey="failed" name="Failed" stackId="runs" fill={STATUS_COLOR.failed} radius={[0, 0, 0, 0]} />
                <Bar dataKey="other" name="In progress / pending" stackId="runs" fill={STATUS_COLOR.other} radius={[4, 4, 0, 0]} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
      </div>

      <div className="bg-gray-800/80 backdrop-blur-sm rounded-xl border border-gray-700/50 p-6">
        <button
          onClick={() => setShowTable((v) => !v)}
          className="text-xs font-bold text-indigo-300 hover:text-indigo-200 uppercase tracking-wider"
        >
          {showTable ? "Hide" : "Show"} data table
        </button>
        {showTable && (
          <div className="mt-4 overflow-x-auto">
            <table className="w-full text-sm text-left">
              <thead>
                <tr className="text-gray-400 text-[11px] uppercase tracking-wider border-b border-gray-700/50">
                  <th className="py-2 pr-4">Date</th>
                  <th className="py-2 pr-4">Succeeded</th>
                  <th className="py-2 pr-4">Failed</th>
                  <th className="py-2 pr-4">Other</th>
                  <th className="py-2 pr-4">Total</th>
                  <th className="py-2 pr-4">Completion %</th>
                  <th className="py-2 pr-4">Failure %</th>
                </tr>
              </thead>
              <tbody>
                {chartData.map((row) => (
                  <tr key={row.date} className="border-b border-gray-800/80 text-gray-300">
                    <td className="py-2 pr-4">{row.date}</td>
                    <td className="py-2 pr-4">{row.succeeded}</td>
                    <td className="py-2 pr-4">{row.failed}</td>
                    <td className="py-2 pr-4">{row.other}</td>
                    <td className="py-2 pr-4">{row.total}</td>
                    <td className="py-2 pr-4">{row.completionRate}%</td>
                    <td className="py-2 pr-4">{row.failureRate}%</td>
                  </tr>
                ))}
                {chartData.length === 0 && (
                  <tr>
                    <td className="py-4 text-gray-500" colSpan={7}>
                      No workflow runs in this window yet.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}
