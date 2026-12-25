import { createRouter, createWebHistory, type LocationQuery } from 'vue-router'
import { getSession, session } from '../api/client'
import type { ProjectPathItem } from '../api/jobs'
import Login from '../pages/Login.vue'
import Dashboard from '../pages/Dashboard.vue'
import Jobs from '../pages/Jobs.vue'
import Computers from '../pages/Computers.vue'
import Queue from '../pages/Queue.vue'

export interface ProjectPlace { folder?: string; archived: boolean }

declare module 'vue-router' {
  interface RouteMeta {
    projectPath?: ProjectPathItem[]
  }
}

export function projectPlace(query: LocationQuery): ProjectPlace {
  const folder = typeof query.folder === 'string' && /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(query.folder)
    ? query.folder : undefined
  return { folder, archived: query.archived === 'true' }
}

export function projectQuery(place: ProjectPlace) {
  return { folder: place.folder, archived: place.archived ? 'true' : undefined }
}

export function projectRoute(place: ProjectPlace) {
  return { name: 'projects', query: projectQuery(place) }
}

export function projectJobRoute(id: string, place: ProjectPlace) {
  return { name: 'job-detail', params: { id }, query: { from: 'projects', ...projectQuery(place) } }
}

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/login', name: 'login', component: Login },
    { path: '/', redirect: '/dashboard' },
    { path: '/dashboard', name: 'dashboard', component: Dashboard },
    { path: '/projects', name: 'projects', component: () => import('../pages/Projects.vue') },
    { path: '/jobs', name: 'jobs', component: Jobs },
    { path: '/jobs/queue', name: 'queue', component: Queue },
    { path: '/jobs/:id', name: 'job-detail', component: () => import('../pages/JobDetail.vue') },
    { path: '/computers', name: 'computers', component: Computers },
  ],
})

router.beforeEach(async (to) => {
  if (to.name === 'login') return session.value ? '/dashboard' : true
  if (!session.value) {
    try {
      await getSession()
    } catch {
      return { name: 'login', query: { unavailable: 'true' } }
    }
  }
  if (!session.value) return { name: 'login' }
})
