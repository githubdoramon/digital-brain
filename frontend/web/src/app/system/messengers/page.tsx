import SlackManager from "@/components/messaging/SlackManager";
import TeamsManager from "@/components/messaging/TeamsManager";
import MessagingManager from "@/components/messaging/MessagingManager";

export default async function MessengersPage({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const params = await searchParams;
  if (params.provider === "teams" || params.provider === "slack") {
    const provider = params.provider;
    if (params.view === "archive" || params.view === "people") {
      return <MessagingManager key={provider} provider={provider} />;
    }
    return provider === "teams" ? <TeamsManager /> : <SlackManager />;
  }
  const provider = params.provider === "telegram" ? "telegram" : "whatsapp";
  return <MessagingManager key={provider} provider={provider} />;
}
