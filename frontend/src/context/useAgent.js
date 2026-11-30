import { createContext, useContext } from 'react'

export const AgentContext = createContext(null)

export const useAgent = () => {
  const context = useContext(AgentContext)
  if (!context) {
    throw new Error('useAgent must be used within an AgentProvider')
  }
  return context
}
