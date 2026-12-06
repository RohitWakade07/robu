import { useEffect, useMemo, useRef, useState } from 'react'
import type { MouseEvent } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { api } from '../../api/client'
import { Button, Card } from '../../components/ui'
import type { NavigationGrid, NavigationPose, PlannedRoute } from '../../types'

function toGrid(map: NavigationGrid, point: Pick<NavigationPose, 'x' | 'y'>) {
  const { origin, resolution, height } = map
  const x = point.x - origin.x
  const y = point.y - origin.y
  const c = Math.cos(origin.yaw)
  const s = Math.sin(origin.yaw)
  return [(c * x + s * y) / resolution, height - (-s * x + c * y) / resolution]
}

function toWorld(map: NavigationGrid, col: number, row: number, yaw: number): NavigationPose {
  const x = (col + 0.5) * map.resolution
  const y = (map.height - row - 0.5) * map.resolution
  const c = Math.cos(map.origin.yaw)
  const s = Math.sin(map.origin.yaw)
  return { x: map.origin.x + c * x - s * y, y: map.origin.y + s * x + c * y, yaw }
}

export function LiveNavigationMap() {
  const snapshot = useQuery({
    queryKey: ['robot-communication', 'navigation-map'],
    queryFn: api.robotCommunication.navigationMap,
    refetchInterval: 1000,
    retry: false,
  })
  const state = snapshot.isError ? undefined : snapshot.data
  const map = state?.map
  const [selection, setSelection] = useState<{ mode: 'plan' | 'initialize'; pose: NavigationPose }>()
  const [angle, setAngle] = useState('0')
  const [notice, setNotice] = useState('')
  const [route, setRoute] = useState<PlannedRoute>()
  const svg = useRef<SVGSVGElement>(null)
  const cells = map?.cells
  const width = map?.width ?? 0
  const height = map?.height ?? 0
  const bytes = useMemo(() => cells ? atob(cells) : '', [cells])
  const raster = useMemo(() => {
    if (!bytes) return ''
    const canvas = document.createElement('canvas')
    canvas.width = width
    canvas.height = height
    const context = canvas.getContext('2d')
    if (!context) return ''
    const image = context.createImageData(width, height)
    for (let row = 0; row < height; row++) {
      for (let col = 0; col < width; col++) {
        const occupancy = bytes.charCodeAt((height - row - 1) * width + col)
        const offset = (row * width + col) * 4
        const shade = Math.round(232 - occupancy * 2)
        image.data.set(occupancy === 255 ? [68, 81, 98, 255] : [shade, shade, shade, 255], offset)
      }
    }
    context.putImageData(image, 0, 0)
    return canvas.toDataURL()
  }, [bytes, width, height])

  const mapIdentity = map && [state.mode, map.frame, map.width, map.height, map.resolution,
    map.origin.x, map.origin.y, map.origin.yaw].join(':')
  useEffect(() => {
    setSelection(undefined)
    setRoute(undefined)
    setNotice('')
  }, [mapIdentity])

  const action = useMutation({
    mutationFn: async (selected: NonNullable<typeof selection>) => {
      if (selected.mode === 'plan') return api.robotCommunication.planRoute(selected.pose)
      await api.robotCommunication.setInitialPose({ ...selected.pose, yaw: Number(angle) * Math.PI / 180 })
    },
    onSuccess: (result) => {
      setRoute(result ?? undefined)
      setSelection(undefined)
      setNotice(result ? 'Route calculated' : 'Initial pose sent to AMCL')
    },
    onError: (error) => setNotice(error.message),
  })
  const [pickMode, setPickMode] = useState<'plan' | 'initialize'>('plan')
  const saveMap = useMutation({
    mutationFn: api.robotCommunication.exportNavigationMap,
    onSuccess: (archive) => {
      const url = URL.createObjectURL(archive)
      const link = document.createElement('a')
      link.href = url
      link.download = 'warehouse-map.zip'
      document.body.appendChild(link)
      link.click()
      link.remove()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    },
  })

  function select(event: MouseEvent<SVGSVGElement>) {
    const transform = svg.current?.getScreenCTM()
    if (!map || !transform || action.isPending) return
    const point = new DOMPoint(event.clientX, event.clientY).matrixTransform(transform.inverse())
    const col = Math.floor(point.x)
    const row = Math.floor(point.y)
    if (col < 0 || col >= map.width || row < 0 || row >= map.height) return
    if (bytes.charCodeAt((map.height - row - 1) * map.width + col) >= 50) {
      setNotice('Select a known free cell.')
      return
    }
    setRoute(undefined)
    setNotice('')
    setSelection({ mode: pickMode, pose: toWorld(map, col, row, state.pose?.yaw ?? 0) })
  }

  const robot = map && state.pose ? toGrid(map, state.pose) : undefined
  const selected = map && selection ? toGrid(map, selection.pose) : undefined
  const markSize = Math.max(width, height) / 100
  const trail = map && state.trajectory?.filter((segment) => segment.length > 1)
    .map((segment) => segment.map((point, index) =>
      `${index === 0 ? 'M' : 'L'}${toGrid(map, point).join(',')}`).join(' ')).join(' ')

  return (
    <Card className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="text-sm font-semibold text-text-primary">Live robot map</h2>
        {map && <span className="text-xs text-text-secondary">
          {state.mode === 'slam' ? 'SLAM mapping' : state.mode === 'amcl' ? 'AMCL localization' : 'ROS occupancy grid'}
          {' · '}{state.pose ? 'Robot pose available' : 'Waiting for robot pose'}
          {' · '}{state.planner_ready ? 'Planner ready' : 'Planner waiting'}
        </span>}
      </div>
      {state?.odometry && <p className="text-xs text-text-secondary">
        Wheel odometry · X {state.odometry.x.toFixed(2)} m · Y {state.odometry.y.toFixed(2)} m
        {' · '}{(state.odometry.yaw * 180 / Math.PI).toFixed(1)}°
      </p>}
      {!map && <p className="text-sm text-text-secondary">
        {snapshot.isError ? snapshot.error.message : 'Waiting for a ROS occupancy grid.'}
      </p>}
      {map && <>
        <div className="flex flex-wrap gap-2">
          <Button variant={pickMode === 'plan' ? 'primary' : 'ghost'} onClick={() => {
            setPickMode('plan')
            setSelection(undefined)
          }}>Plan route</Button>
          {state.can_initialize && <Button variant={pickMode === 'initialize' ? 'primary' : 'ghost'} onClick={() => {
            setPickMode('initialize')
            setSelection(undefined)
          }}>Set initial pose</Button>}
          <Button variant="ghost" onClick={() => saveMap.mutate()} disabled={saveMap.isPending}>
            {saveMap.isPending ? 'Saving map…' : 'Save map'}
          </Button>
        </div>
        <svg
          ref={svg}
          viewBox={`0 0 ${width} ${height}`}
          onClick={select}
          className="block h-[460px] w-full cursor-crosshair rounded-lg bg-[#283547]"
          aria-label="Occupancy map. Select a free cell for a destination or initial pose."
        >
          <image href={raster} width={width} height={height} style={{ imageRendering: 'pixelated' }} />
          {route?.frame === map.frame && <polyline
            points={route.points.map((point) => toGrid(map, point).join(',')).join(' ')}
            fill="none" stroke="#00a8e8" strokeWidth={markSize * 0.6} strokeLinejoin="round"
          />}
          {trail && <path d={trail} fill="none" stroke="#b42383" strokeWidth="3"
            strokeDasharray="6 3" strokeLinecap="round" strokeLinejoin="round"
            vectorEffect="non-scaling-stroke" pointerEvents="none" />}
          {robot && state.pose && <g transform={`translate(${robot.join(' ')}) rotate(${(map.origin.yaw - state.pose.yaw) * 180 / Math.PI})`}>
            <circle r={markSize} fill="#facc15" stroke="#0f172a" strokeWidth={markSize * 0.2} />
            <path d={`M0 0 H${markSize * 2}`} stroke="#facc15" strokeWidth={markSize * 0.5} />
          </g>}
          {selected && <circle cx={selected[0]} cy={selected[1]} r={markSize}
            fill="#22d3ee" stroke="#0f172a" strokeWidth={markSize * 0.2} />}
        </svg>
        {(trail || route?.frame === map.frame) && <div className="flex flex-wrap gap-4 text-xs text-text-secondary">
          {trail && <span className="flex items-center gap-2">
            <span className="w-5 border-t-2 border-dashed border-[#b42383]" aria-hidden="true" />
            Driven trajectory
          </span>}
          {route?.frame === map.frame && <span className="flex items-center gap-2">
            <span className="w-5 border-t-2 border-[#00a8e8]" aria-hidden="true" />
            Planned route
          </span>}
        </div>}
        {selection && <div className="flex flex-wrap items-center gap-3 text-sm text-text-secondary">
          <span>X {selection.pose.x.toFixed(2)} m · Y {selection.pose.y.toFixed(2)} m</span>
          {selection.mode === 'initialize' && <label className="flex items-center gap-2">
            Heading (°)
            <input type="number" value={angle} onChange={(event) => setAngle(event.target.value)}
              className="w-24 rounded border border-border-primary bg-bg-secondary px-2 py-1" />
          </label>}
          <Button onClick={() => action.mutate(selection)} disabled={action.isPending ||
            (selection.mode === 'plan' ? !state.planner_ready : !state.can_initialize || angle === '')}>
            {selection.mode === 'plan' ? 'Calculate route' : 'Publish initial pose'}
          </Button>
        </div>}
        {notice && <p aria-live="polite" className="text-sm text-text-secondary">{notice}</p>}
        {saveMap.isError && <p role="alert" className="text-sm text-text-secondary">
          {saveMap.error.message}
        </p>}
      </>}
    </Card>
  )
}
