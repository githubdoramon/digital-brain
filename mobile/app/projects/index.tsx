import { Redirect } from 'expo-router';

export default function ProjectsPage() {
  return <Redirect href={{ pathname: '/home/entities', params: { entity: 'projects' } }} />;
}
