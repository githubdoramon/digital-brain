import TeamsManager from "@/components/messaging/TeamsManager";
import MessagingManager from "@/components/messaging/MessagingManager";

export default async function MessengersPage({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const params = await searchParams;
  if (params.provider === "teams" && params.view !== "archive" && params.view !== "people") return <TeamsManager />;
  if (params.provider === "teams") return <MessagingManager key="teams" provider="teams" />;
  const provider = params.provider === "telegram" ? "telegram" : "whatsapp";
  return <MessagingManager key={provider} provider={provider} />;
}
